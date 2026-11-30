"""Market capture and sealed-panel delivery. A separately owned Meridian council is opt-in."""

from __future__ import annotations

import asyncio
import functools
import getpass
import itertools
import logging
import math
import random
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass

import httpx

from config import Settings
from data_collector import POC_FIELDS, DataCollector, Record, market_rows
from deriv_auth import Account, parse_credentials
from deriv_oauth_and_ws import DerivSession, NoTouchSpec
from deriv_wire import BrokerError, Disconnected, Pacer, Wire
from research_store import ResearchStore
from window_clock_and_matrix import (
    Frame,
    Market,
    matrix_slice,
    quantity,
    signed,
    window_start,
)

PUBLIC = "wss://api.derivws.com/trading/v1/options/ws/public"
LOG = logging.getLogger(__name__)


class Writer:
    """SQLite connection, CPU replay and fits never run on the socket event loop."""

    def __init__(self, path, plan):
        self.path, self.plan = path, plan
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="notouch-ledger")

    async def call(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(
            self.pool, functools.partial(fn, *args)
        )

    def _open(self):
        self.store = ResearchStore(self.path, self.plan)
        self.collector = DataCollector(self.store)
        self.plan = self.store.plan

    async def __aenter__(self):
        try:
            await self.call(self._open)
        except BaseException:
            self.pool.shutdown()
            raise
        return self

    async def __aexit__(self, *_):
        await self.call(self.store.close)
        self.pool.shutdown()

    def history(self):
        return float(self.store.meta("received", -1)), [
            r[0] for r in self.store.db.execute("SELECT symbol FROM markets")
        ]


class ExchangeClock:
    def __init__(self, epoch, midpoint):
        self.base = epoch + 0.5
        self.mono = midpoint

    def now(self):
        return self.base + time.monotonic() - self.mono

    @classmethod
    async def sync(cls, wire):
        sent = 0.0

        def stamp():
            nonlocal sent
            sent = time.monotonic()

        epoch = await wire.request({"time": 1}, guard=stamp)
        end = time.monotonic()
        if type(epoch) is not int or end - sent > 2:
            raise BrokerError("Exchange clock unavailable or uncertain.", "ClockSkew")
        return cls(epoch, (sent + end) / 2)


async def discover(wire, legacy, selection, currency):
    key = "symbol" if legacy else "underlying_symbol"
    out = {}
    errors = {}
    rows = await wire.request({"active_symbols": "brief", "contract_type": ["NOTOUCH"]})

    async def scan(row):
        symbol = row.get(key)
        if not isinstance(symbol, str):
            errors["missing_symbol"] = "InvalidMetadata"
            return
        if selection and symbol not in selection:
            return
        msg = {"contracts_for": symbol}
        if legacy:
            msg["currency"] = currency
        try:
            specs = (await wire.request(msg))["available"]
            if not any(s.get("contract_type") == "NOTOUCH" for s in specs):
                return
            market = Market.from_deriv(symbol, row["pip" if legacy else "pip_size"], specs)
            out[symbol] = (
                market,
                row.get("exchange_is_open") == 1 and row.get("is_trading_suspended") == 0,
            )
        except BrokerError as exc:
            errors[symbol] = exc.code
        except (ValueError, TypeError, KeyError):
            errors[symbol] = "InvalidMetadata"

    for i in range(0, len(rows), 4):
        await asyncio.gather(*(scan(r) for r in rows[i : i + 4]))
    return out, errors


def schedule(collector, markets, epoch, budget, rng):
    import json

    if not markets or budget <= 0 or collector.store.meta("quarantined"):
        return []
    names = sorted(markets)
    result = []
    used = set()
    cycle = window_start(epoch)
    for slot in range(budget):
        symbol = names[(epoch * budget + slot) % len(names)]
        m = markets[symbol]
        if epoch % 300 >= 296:
            continue
        # Recon probes calibrate price surfaces but are never execution candidates.
        cells = [
            c
            for c in matrix_slice(m, epoch, collector.plan, recon_probe=True)
            if c.allowed and (symbol, c.offset, c.tenor) not in used
        ]
        if not cells:
            continue
        row = collector.db.execute(
            "SELECT data FROM features WHERE symbol=? AND w=? AND epoch<=? ORDER BY epoch DESC LIMIT 1",
            (symbol, cycle, epoch),
        ).fetchone()
        f = Frame(**json.loads(row[0])) if row else None
        model = collector._model(collector._version(cycle), cycle)
        freq = {
            (r[0], r[1]): r[2]
            for r in collector.db.execute(
                "SELECT offset,tenor,count(*) FROM quotes WHERE symbol=? AND at BETWEEN ? AND ? GROUP BY offset,tenor",
                (symbol, epoch - 60, epoch),
            )
        }
        weights = []
        for cell in cells:
            base = model.predict(f, m, cell).fpt if f is not None else None
            ucb = model.priority(f, cell, 0.5 if base is None else base)
            weights.append(
                math.exp(min(4.0, max(-4.0, ucb)))
                / math.sqrt(1 + freq.get((signed(cell.offset), cell.tenor), 0))
            )
        total = sum(weights)
        weights = [0.25 / len(cells) + 0.75 * x / total for x in weights]
        i = rng.choices(range(len(cells)), weights, k=1)[0]
        c = cells[i]
        used.add((symbol, c.offset, c.tenor))
        result.append(
            (
                symbol,
                c.tenor,
                signed(c.offset),
                cycle + 300 if c.tenor == "aligned" else None,
                weights[i],
            )
        )
    return result


async def price(wire, spec, account, legacy):
    result = await wire.request(spec.message(account, "v3" if legacy else "pkce"))
    try:
        if (
            not isinstance(result.get("id"), str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", result["id"])
            or min(quantity(result["ask_price"]), quantity(result["payout"])) <= 0
        ):
            raise ValueError
        return {
            "id": result["id"],
            "ask": str(result["ask_price"]),
            "payout": str(result["payout"]),
            "spot_time": result.get("spot_time"),
            "spot": str(result["spot"]) if result.get("spot") is not None else None,
            "start": result.get("date_start"),
            "expiry": result.get("date_expiry"),
        }
    except (ValueError, KeyError, TypeError):
        raise BrokerError("Incomplete research proposal.", "InvalidQuote") from None


@dataclass(frozen=True, slots=True)
class MarketSegment:
    now: Callable
    alive: Callable
    current: Callable
    stable: Callable


async def capture_connection(
    wire,
    writer,
    *,
    legacy=False,
    symbols=(),
    quote_budget=1,
    account=None,
    still_selected=lambda: True,
    stop=None,
    queue_limit=8192,
    agents=False,
    price_session=None,
    council=None,
):
    """Observe one dedicated connection. Disconnect/overflow forces a new capture segment."""
    if council and (not agents or not account or not price_session):
        raise ValueError("A council requires the selected, private agent feed")
    if agents and str(writer.path) == ":memory:":
        raise ValueError("Live agents need a WAL file for their independent reader")
    plan = writer.plan
    clock = await ExchangeClock.sync(wire)
    stop = stop or asyncio.Event()
    source = uuid.uuid4().hex
    seq = itertools.count(1)
    queue = asyncio.Queue(maxsize=queue_limit)
    broken = asyncio.Event()
    fault = None
    live_markets = {}
    subs = {}
    quotes = set()
    rng = random.Random()
    desk_queue = asyncio.Queue(maxsize=1)
    missed_rounds = 0
    completions = {}
    last_tick = {}
    universe_at = -1.0
    last_mark = {}
    mark_queue = asyncio.Queue(maxsize=256)

    def alive():
        return (
            not broken.is_set()
            and not wire.closed.is_set()
            and not stop.is_set()
            and still_selected()
        )

    def current(symbol, cutoff):
        tick = last_tick.get(symbol)
        return (
            alive()
            and symbol in live_markets
            and tick is not None
            and 0 <= int(cutoff) - tick[0] <= plan.max_gap_s
            and tick[1] <= cutoff
        )

    segment = MarketSegment(clock.now, alive, current, lambda cutoff: universe_at <= cutoff)

    async def marks():
        while True:
            row, at = await mark_queue.get()
            cid = row["contract_id"]
            if last_mark.get(cid) == at:
                await council.mark(
                    account.id, row, at, segment, lambda cid=cid, at=at: last_mark.get(cid) == at
                )

    scoped = OrderedDict()  # in-memory only: receipt -> genuine session-owned Proposal

    summaries = {}  # accessed only by the serial desk reader, never by an HTTP request

    def read_frame(symbol, epoch):
        from agent_evidence import load_evidence

        with ResearchStore(writer.path, read_only=True) as reader:
            x = load_evidence(reader, symbol, epoch)
            if council:
                from terminal_projection import learning_view

                if symbol not in summaries or summaries[symbol][0] != x.clock.start:
                    summaries[symbol] = x.clock.start, learning_view(reader, symbol, x.clock.start)
            return x, summaries[symbol][1] if council else None

    async def desk():
        from agent_feedback import receipt_for
        from agents_notouch import evaluate_async

        # Entirely separate from the WAL writer. A slow round has its real
        # completion receipt, never a timestamp copied from its input.
        while True:
            epoch, names = await desk_queue.get()
            for symbol in names:
                x, lessons = await asyncio.to_thread(read_frame, symbol, epoch)
                c = x.subject
                quote = (
                    scoped.get((symbol, c.tenor, signed(c.offset), c.price.at))
                    if c and c.price
                    else None
                )
                if not still_selected():
                    return
                panel = await evaluate_async(x, session=price_session, proposal=quote)
                body = receipt_for(panel)
                if body and still_selected() and not stop.is_set():
                    completed = asyncio.get_running_loop().create_future() if council else None
                    at = emit("agent_round", body, completed)
                    if completed is not None and at is not None:
                        await completed
                        if not alive():
                            return
                        cid = await council.round(x, panel, quote, at, segment, lessons)
                        if cid is not None and alive():
                            try:
                                position(
                                    await wire.request(
                                        {"proposal_open_contract": 1, "contract_id": cid}
                                    )
                                )
                            except BrokerError as exc:
                                LOG.warning("Awaiting official position stream (%s)", exc.code)
                elif council and alive():
                    await council.round(x, panel, None, clock.now(), segment, lessons)

    def failed(err):
        nonlocal fault
        if not broken.is_set():
            fault = err
            broken.set()

    def emit(kind, body, completed=None):
        nonlocal universe_at
        if broken.is_set():
            return
        try:
            at = clock.now()
            if kind in {"segment", "gap", "market", "inactive", "tick", "quote", "contract"}:
                universe_at = at
            n = next(seq)
            queue.put_nowait(Record(kind, at, body, source, n, time.monotonic_ns()))
            if completed is not None:
                completions[n] = completed
            return at
        except asyncio.QueueFull:
            failed(BrokerError("Research queue overflow.", "Overflow"))

    async def consume():
        nonlocal missed_rounds
        while True:
            item = await queue.get()
            if item is None:
                return
            batch = [item]
            done = False
            while len(batch) < 256 and not queue.empty():
                item = queue.get_nowait()
                if item is None:
                    done = True
                    break
                batch.append(item)
            await writer.call(writer.collector.ingest, batch)
            if council:
                for item in batch:
                    f = completions.pop(item.seq, None)
                    if f is not None and not f.done():
                        f.set_result(True)
                    if item.kind == "contract" and not broken.is_set():
                        try:
                            mark_queue.put_nowait((item.body, item.at))
                        except asyncio.QueueFull:
                            failed(BrokerError("Guardian behind receipt stream.", "Overflow"))
            if agents:
                for item in batch:
                    epoch = int(item.at)
                    if item.kind != "advance" or (not council and epoch % 300 < 120):
                        continue
                    if desk_queue.full():
                        desk_queue.get_nowait()
                        missed_rounds += 1
                    desk_queue.put_nowait((epoch, tuple(sorted(live_markets))))
            if done:
                return

    def tick(symbol, row):
        try:
            if (
                row.get("symbol") != symbol
                or type(row.get("epoch")) is not int
                or quantity(row["quote"]) <= 0
            ):
                raise ValueError
            if row["epoch"] > clock.now() + 1:
                failed(BrokerError("Tick ahead of exchange clock.", "ClockSkew"))
                return
            at = emit("tick", {"symbol": symbol, "epoch": row["epoch"], "price": str(row["quote"])})
            if at is not None:
                last_tick[symbol] = row["epoch"], at
        except (KeyError, TypeError, ValueError):
            failed(BrokerError("Missing tick fields; segment is incomplete.", "MissingTick"))

    def position(row):
        if not isinstance(row, dict) or row.get("contract_type") != "NOTOUCH":
            return
        symbol = row.get("underlying_symbol") or row.get("underlying")
        if not symbol or (symbols and symbol not in symbols):
            return
        if (
            not row.get("contract_id")
            or not (row.get("purchase_time") or row.get("date_start"))
            or not row.get("status")
        ):
            return
        from decimal import Decimal

        body = {
            k: str(row[k]) if isinstance(row[k], Decimal) else row[k]
            for k in POC_FIELDS
            if row.get(k) is not None
        }
        if council:
            link = council.link(account.id, body)
            if link:
                body["link"] = link
        at = emit("contract", dict(body, scope=account.id))
        if council and at is not None:
            last_mark[body["contract_id"]] = at
            if len(last_mark) > 1024:
                for cid in list(last_mark)[:256]:
                    last_mark.pop(cid, None)

    async def register(previous=()):
        catalogue, errors = await discover(wire, legacy, set(symbols or ()), plan.currency)
        if errors:
            LOG.warning("NOTOUCH metadata unavailable: %s", errors)
        for name, (market, enabled) in sorted(catalogue.items()):
            emit(
                "market",
                {
                    "symbol": name,
                    "pip": str(market.pip),
                    "contracts": market_rows(market),
                    "open": enabled,
                },
            )
            if enabled:
                live_markets[name] = market
                if name not in subs:
                    subs[name] = await wire.subscribe(
                        {"ticks": name}, functools.partial(tick, name), failed
                    )
            elif name in subs:
                await subs.pop(name).close()
                live_markets.pop(name, None)
        for name in (set(previous) | set(subs)) - catalogue.keys():
            emit("inactive", {"symbol": name})
            if name in subs:
                await subs.pop(name).close()
            live_markets.pop(name, None)
        if not live_markets and not account:
            raise BrokerError("No open NOTOUCH symbols in the selected universe.", "MarketClosed")

    async def quote(job):
        symbol, tenor, off, target, prop = job
        body = {
            "symbol": symbol,
            "tenor": tenor,
            "offset": off,
            "target": target,
            "propensity": prop,
            "stake": str(plan.stake),
            "currency": plan.currency,
            "origin": ("public" if not account else "demo" if account.demo else "real")
            + ("_v3" if legacy else "_options"),
        }
        timing = (
            {"date_expiry": target} if target else {"duration": int(tenor[:-1]), "unit": tenor[-1]}
        )
        spec = NoTouchSpec(symbol=symbol, barrier=off, stake=plan.stake, **timing)
        bound = None
        try:
            if price_session:
                if not still_selected():
                    return
                # Spend the *same* quote slot on the reconciled account wire. No
                # second quote request and no order method on the agent interface.
                bound = await price_session.proposal(spec)
                if not still_selected() or bound.account_id != account.id:
                    return
                body.update(
                    id=bound.id,
                    ask=str(bound.ask),
                    payout=str(bound.payout),
                    spot_time=bound.spot_time,
                    spot=str(bound.spot) if bound.spot is not None else None,
                    start=bound.date_start,
                    expiry=bound.date_expiry,
                )
            else:
                body.update(
                    await price(
                        wire, spec, account or Account("", plan.currency, None, False), legacy
                    )
                )
        except BrokerError as exc:
            body.update(
                state="unavailable"
                if exc.code in ("Disconnected", "Timeout", "InvalidQuote", "RateLimit")
                else "provider_rejected",
                reason=exc.code,
            )
        at = emit("quote", body)
        if bound and at is not None:
            scoped[symbol, tenor, off, at] = bound
            if len(scoped) > 128:
                scoped.popitem(last=False)

    async def timer():
        next_sec = int(clock.now()) + 1
        while True:
            await asyncio.sleep(max(0, next_sec - clock.now()))
            now = int(clock.now())
            next_sec = now + 1
            if not still_selected():
                raise BrokerError("Account changed; rebind the research socket.", "AccountChanged")
            emit("advance", {})
            room = quote_budget - len(quotes)
            if room > 0:
                jobs = await writer.call(
                    schedule, writer.collector, live_markets.copy(), now, room, rng
                )
                if int(clock.now()) != now or not still_selected():
                    continue  # never spend a new second's budget on a backlog
                for job in jobs:
                    task = asyncio.create_task(quote(job))
                    quotes.add(task)

                    def finished(t):
                        quotes.discard(t)
                        if not t.cancelled() and t.exception():
                            failed(BrokerError("Research quote task failed.", "InvalidQuote"))

                    task.add_done_callback(finished)

    async def refresh():
        last = clock.now()
        while True:
            await asyncio.sleep(25)
            checked = await ExchangeClock.sync(wire)
            if abs(checked.now() - clock.now()) > 2:
                raise BrokerError("Server clock drift; terminate capture segment.", "ClockSkew")
            if clock.now() - last >= 300:
                await register()
                last = clock.now()

    consumer = asyncio.create_task(consume())
    background = []
    try:
        previous, names = await writer.call(writer.history)
        if previous >= 0:
            if previous >= clock.now():
                raise BrokerError("Ledger watermark is ahead of this feed.", "ClockSkew")
            emit("segment", {"start": math.nextafter(previous, math.inf), "reason": "restart"})
        await register(names)
        if account:
            await wire.subscribe({"proposal_open_contract": 1}, position, failed)
            port = await wire.request({"portfolio": 1, "contract_type": ["NOTOUCH"]})
            ids = {r["contract_id"] for r in port["contracts"]}
            stmt = await wire.request({"statement": 1, "limit": 100, "description": 1})
            ids.update(
                r["contract_id"]
                for r in stmt["transactions"]
                if r.get("contract_id") and (r.get("shortcode") or "").startswith("NOTOUCH_")
            )
            for cid in sorted(ids):
                try:
                    position(await wire.request({"proposal_open_contract": 1, "contract_id": cid}))
                except BrokerError as exc:
                    LOG.warning("Contract snapshot unavailable (%s)", exc.code)
        background = [
            asyncio.create_task(c)
            for c in (timer(), refresh(), wire.closed.wait(), broken.wait(), stop.wait())
        ]
        if council:
            council.bind(segment)
            background.append(asyncio.create_task(marks()))
        if agents:
            background.append(asyncio.create_task(desk()))
        done, _ = await asyncio.wait([*background, consumer], return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
        if not stop.is_set():
            raise fault or Disconnected()
    except BrokerError as exc:
        fault = fault or exc
        raise
    finally:
        broken.set()
        if council:
            council.unbind(segment)
        for task in [*background, *quotes]:
            task.cancel()
        await asyncio.gather(*background, *quotes, return_exceptions=True)
        if not consumer.done():
            # A failed writer must not deadlock shutdown behind a full queue.
            signal = asyncio.create_task(queue.put(None))
            await asyncio.wait([signal, consumer], return_when=asyncio.FIRST_COMPLETED)
            signal.cancel()
            with suppress(asyncio.CancelledError):
                await signal
        await consumer
        end = clock.now()
        code = fault.code if fault else "Disconnected"
        reason = {
            "ClockSkew": "clock_skew",
            "Overflow": "overflow",
            "MissingTick": "missing_tick",
        }.get(code, "disconnect")

        def terminate():
            if not writer.store.db.execute(
                "SELECT 1 FROM ingest WHERE source=? LIMIT 1", (source,)
            ).fetchone():
                return
            last = float(writer.store.meta("received"))
            start = math.nextafter(last, math.inf)
            if start <= end:
                writer.collector.ingest(
                    [
                        Record(
                            "segment",
                            end,
                            {"start": start, "reason": reason},
                            source,
                            next(seq),
                            time.monotonic_ns(),
                        )
                    ]
                )

        await writer.call(terminate)
        if missed_rounds:
            LOG.warning(
                "Skipped %s superseded shadow desk seconds; no forecasts backfilled.", missed_rounds
            )


async def run_live(
    writer,
    cfg,
    *,
    legacy=False,
    session=None,
    symbols=(),
    quote_budget=1,
    stop=None,
    dial=Wire.open,
    agents=False,
    council=None,
):
    """Optional signed-in Phase 1 session. Only its authorised read/price socket is used."""
    stop = stop or asyncio.Event()
    pacer = Pacer(cfg.ws_requests_per_second)
    delay = 1
    while not stop.is_set():
        wire = None
        started = time.monotonic()
        try:
            account = None
            generation = None
            if session:
                aid = session.active_id
                if not aid:
                    raise ValueError("Sign in before attaching research")
                account = session.identity.accounts[aid]
                generation = session.generation
                legacy = session.cfg.deriv_mode == "v3"
                if account.currency != writer.plan.currency:
                    raise ValueError("Research plan currency differs from selected account")
                wire = await session.identity.connect_account(account)
            else:
                if legacy and not cfg.deriv_app_id:
                    raise ValueError("Legacy research requires DERIV_APP_ID")
                url = (
                    "wss://ws.derivws.com/websockets/v3?app_id=" + cfg.deriv_app_id
                    if legacy
                    else PUBLIC
                )
                wire = await dial(url, pacer, cfg.ws_timeout_s)
            await capture_connection(
                wire,
                writer,
                legacy=legacy,
                symbols=symbols,
                quote_budget=quote_budget,
                account=account,
                agents=agents,
                price_session=session if agents else None,
                council=council,
                still_selected=lambda generation=generation, account=account: (
                    not session
                    or (
                        session.generation == generation
                        and session.active_id == account.id
                        and account.currency == writer.plan.currency
                    )
                ),
                stop=stop,
            )
        except BrokerError as exc:
            if exc.code in ("InvalidToken", "PermissionDenied", "InvalidAccount"):
                raise
            LOG.warning("Research segment ended (%s); next segment records a gap.", exc.code)
        finally:
            if wire:
                await wire.close()
        if time.monotonic() - started > 60:
            delay = 1
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), delay + random.random())
        delay = min(30, delay * 2)


async def live_cli(args, plan):
    cfg = Settings.load().model_copy(update={"execution_mode": "off"})
    session = None
    async with (
        Writer(args.db, plan) as writer,
        httpx.AsyncClient(timeout=cfg.ws_timeout_s, trust_env=False) as http,
    ):
        try:
            if args.account:
                import sys

                if not sys.stdin.isatty():
                    raise ValueError("Use a local terminal for private sign-in")
                session = DerivSession(cfg, http)
                await session.login(
                    parse_credentials(
                        getpass.getpass("Local read-only Deriv token or legacy redirect: ")
                    )
                )
            await run_live(
                writer,
                cfg,
                legacy=args.legacy,
                session=session,
                symbols=args.symbol,
                quote_budget=args.quote_budget,
                agents=args.agents,
            )
        finally:
            if session:
                await session.close()
