"""Phase 1 broker boundary. Only this account-bound service may issue buys or sells.

HTTP callback/paste routes live in phase1_api; the OAuth adapters are in deriv_auth.
No strategy, browser or language model can provide arbitrary Deriv payloads here.
"""

from __future__ import annotations

import asyncio
import random
import re
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from config import Settings
from deriv_auth import Account, Credentials, DerivIdentity, LoginAttempt
from deriv_wire import BrokerError, Disconnected, Json, OrderUncertain, Pacer, Subscription, Wire


class NoTouchSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    symbol: str = Field(pattern=r"^[A-Za-z0-9_]{2,30}$")
    barrier: str = Field(pattern=r"^[+-][0-9]+(\.[0-9]+)?$", max_length=20)
    stake: Decimal = Field(gt=0, max_digits=16, decimal_places=8)
    duration: int | None = Field(default=None, strict=True, gt=0, le=99999999)
    unit: Literal["s", "m", "t"] | None = None
    date_expiry: int | None = Field(default=None, strict=True, gt=0, le=9999999999)

    @model_validator(mode="after")
    def timing(self):
        if (
            (self.duration is None) == (self.date_expiry is None)
            or (self.duration is None) != (self.unit is None)
            or Decimal(self.barrier) == 0
        ):
            raise ValueError(
                "Use a nonzero signed barrier and either duration + unit or date_expiry"
            )
        return self

    def message(self, account: Account, mode: str) -> Json:
        result = {
            "proposal": 1,
            "contract_type": "NOTOUCH",
            "basis": "stake",
            "amount": self.stake,
            "currency": account.currency,
            "barrier": self.barrier,
            "symbol" if mode == "v3" else "underlying_symbol": self.symbol,
        }
        if self.date_expiry is not None:
            result["date_expiry"] = self.date_expiry
        else:
            result.update(duration=self.duration, duration_unit=self.unit)
        return result


def money(value) -> Decimal:
    try:
        d = Decimal(str(value))
        if d.is_finite():
            return d
    except (InvalidOperation, ValueError):
        pass
    raise BrokerError("Deriv did not supply a finite monetary value.")


@dataclass(frozen=True)
class Proposal:
    id: str
    account_id: str
    spec: NoTouchSpec
    ask: Decimal
    payout: Decimal
    spot_time: int | None
    received: float
    generation: int
    connection: object = field(repr=False, compare=False)
    spot: Decimal | None = None
    date_start: int | None = None
    date_expiry: int | None = None
    currency: str | None = None


POSITION_FIELDS = [
    "contract_id",
    "contract_type",
    "currency",
    "barrier",
    "current_spot",
    "current_spot_time",
    "underlying",
    "underlying_symbol",
    "symbol",
    "date_start",
    "date_expiry",
    "expiry_time",
    "buy_price",
    "bid_price",
    "payout",
    "profit",
    "status",
    "is_sold",
    "is_expired",
    "is_valid_to_sell",
    "entry_spot",
    "entry_spot_time",
    "exit_spot",
    "exit_spot_time",
    "sell_price",
]
TX_FIELDS = [
    "transaction_id",
    "contract_id",
    "action",
    "amount",
    "currency",
    "balance",
    "transaction_time",
    "symbol",
    "underlying_symbol",
]


def public_fields(row: Json, fields: list[str]) -> Json:
    # Keep exact wire decimals and large broker IDs out of JavaScript Number.
    return {
        k: str(row[k]) if isinstance(row[k], Decimal) or k.endswith("_id") else row[k]
        for k in fields
        if row.get(k) is not None
    }


class AccountFeed:
    """Rebuild this account's snapshot on *every* fresh socket, then reduce live deltas."""

    def __init__(self, identity: DerivIdentity, account: Account, changed: Callable):
        self.identity, self.account, self.changed = identity, account, changed
        self.wire: Wire | None = None
        self.task: asyncio.Task | None = None
        self.status = "offline"
        self.error: str | None = None
        self.ping_ms: float | None = None
        self.last_ping = 0.0
        self.risk_revision = 0
        self.positions: dict[str, Json] = {}
        self.activity: OrderedDict[str, Json] = OrderedDict()

    def _balance(self, value):
        # When v3 reports other balances as well, never overwrite a dedicated
        # account feed from a different socket's (possibly older) snapshot.
        def apply(aid, row):
            if aid in self.identity.accounts and (
                aid == self.account.id or not self.identity.selectable(aid)
            ):
                acc = self.identity.accounts[aid]
                if row.get("balance") is not None:
                    if aid == self.account.id:
                        self.risk_revision += 1
                    acc.balance = str(money(row["balance"]))
                    acc.currency = row.get("currency", acc.currency)

        for aid, row in value.get("accounts", {}).items():
            apply(aid, row)
        apply(value.get("loginid", self.account.id), value)
        self.changed()

    def _position(self, row):
        if not isinstance(row, dict) or row.get("contract_id") is None:
            return
        self.risk_revision += 1
        cid = str(row["contract_id"])
        if row.get("is_sold") == 1 or row.get("status") in {"sold", "lost", "won", "cancelled"}:
            self.positions.pop(cid, None)
        else:
            self.positions[cid] = {
                **self.positions.get(cid, {}),
                **public_fields(row, POSITION_FIELDS),
            }

    def _transaction(self, row, *, historical=False):
        if not isinstance(row, dict) or row.get("transaction_id") is None:
            return  # subscription acknowledgement (no transaction yet)
        self.risk_revision += 1
        tx = public_fields(row, TX_FIELDS)
        tx["action"] = row.get("action", row.get("action_type"))
        if tx["action"] == "sell" and not historical:
            self.positions.pop(str(row.get("contract_id")), None)
        self.activity[tx["transaction_id"]] = tx
        self.activity.move_to_end(tx["transaction_id"])
        while len(self.activity) > 100:
            self.activity.popitem(last=False)

    async def _cycle(self, first: asyncio.Future | None):
        wire = self.wire = await self.identity.connect_account(self.account)
        buffered: list[tuple[Callable, Json]] | None = []
        fault: BrokerError | None = None

        def broken(err):
            nonlocal fault
            fault = fault or err
            wire.abort()

        def reducer(fn):
            def update(row):
                if buffered is not None:
                    if len(buffered) >= 4096:
                        broken(BrokerError("Account snapshot overflow; resynchronising."))
                    else:
                        buffered.append((fn, row))
                else:
                    fn(row)
                    self.changed()

            return update

        balance = {"balance": 1}
        if self.identity.cfg.deriv_mode == "v3" and any(
            a not in self.identity.tokens for a in self.identity.accounts
        ):
            balance["account"] = "all"
        self.account.balance = None
        bs = await wire.subscribe(balance, self._balance, broken)
        await bs.wait_first()
        if self.account.balance is None:
            # An all-account stream can first report an inactive sibling account.
            self._balance(await wire.request({"balance": 1}))
        if self.account.balance is None:
            raise BrokerError("No confirmed balance for this account.", "BalanceUnavailable")
        # Empty accounts may not receive a transaction/POC event until their first trade.
        # Install both listeners before the snapshots, without blocking on a first trade.
        await wire.subscribe({"transaction": 1}, reducer(self._transaction), broken)
        await wire.subscribe({"proposal_open_contract": 1}, reducer(self._position), broken)
        portfolio = await wire.request({"portfolio": 1})
        statement = await wire.request({"statement": 1, "limit": 100})
        self.positions.clear()
        self.activity.clear()
        for row in portfolio["contracts"]:
            self._position(row)
        for row in reversed(statement["transactions"]):
            self._transaction(row, historical=True)
        for fn, row in buffered:
            fn(row)
        buffered = None

        sent = 0.0

        def ping_sent():
            nonlocal sent
            sent = time.monotonic()  # exclude the local request pacing queue

        while not wire.closed.is_set():
            if self.identity.expires is not None and time.monotonic() >= self.identity.expires:
                raise BrokerError("Deriv token expired. Sign in again.", "InvalidToken")
            await wire.request({"ping": 1}, guard=ping_sent)
            self.last_ping = sent
            self.ping_ms = (time.monotonic() - sent) * 1000
            self.status, self.error = "live", None
            self.changed()
            if first is not None and not first.done():
                first.set_result(None)
            try:
                await asyncio.wait_for(wire.closed.wait(), 25)
            except TimeoutError:
                continue
        raise fault or Disconnected()

    async def _run(self, first):
        backoff = 1
        while True:
            self.status = "connecting"
            self.changed()
            try:
                await self._cycle(first)
            except Exception as exc:  # noqa: BLE001 -- supervisor must resolve login waiters, without leaking frames
                err = (
                    exc
                    if isinstance(exc, BrokerError)
                    else BrokerError("Invalid or unavailable Deriv account feed.")
                )
                if self.status == "live":
                    backoff = 1
                fatal = err.code in {
                    "InvalidToken",
                    "AuthorizationRequired",
                    "InvalidAccount",
                    "IdentityMismatch",
                    "PermissionDenied",
                }
                self.status, self.error = (
                    ("sign-in required" if fatal else "reconnecting"),
                    str(err),
                )
                if first is not None and not first.done():
                    first.set_exception(err)
                self.changed()
                if fatal:
                    return
            finally:
                self.ping_ms = None
                if self.wire:
                    wire, self.wire = self.wire, None
                    await wire.close()
            await asyncio.sleep(backoff + random.random())
            backoff = min(30, 2 * backoff)

    async def start(self, *, wait: bool):
        await self.stop()
        first = asyncio.get_running_loop().create_future() if wait else None
        self.task = asyncio.create_task(self._run(first), name="deriv-account-feed")
        if first is not None:
            await first

    async def stop(self):
        if self.task:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
            self.task = None
        self.status = "offline"
        self.changed()


class DerivSession:
    """One operator session. Research/model state belongs to the caller, not a socket."""

    def __init__(
        self,
        cfg: Settings,
        http: httpx.AsyncClient,
        *,
        pacer: Pacer | None = None,
        dial=Wire.open,
        changed: Callable = lambda: None,
    ):
        self.cfg, self.changed = cfg, changed
        self.identity = DerivIdentity(cfg, http, pacer or Pacer(cfg.ws_requests_per_second), dial)
        self.feeds: dict[str, AccountFeed] = {}
        self.active_id: str | None = None
        self.generation = 0
        self._lock = asyncio.Lock()
        self._quotes: OrderedDict[str, Proposal] = OrderedDict()
        self._streams: set[Subscription] = set()
        self._contract_streams: set[Subscription] = set()
        self._uncertain_accounts: set[str] = set()

    async def login(self, creds: Credentials, attempt: LoginAttempt | None = None):
        if self.feeds:
            raise BrokerError("Use a fresh session for sign-in.")
        try:
            await self.identity.discover(creds, attempt)
            for aid, acc in self.identity.accounts.items():
                if self.identity.selectable(aid):
                    self.feeds[aid] = AccountFeed(self.identity, acc, self.changed)
            if not self.feeds:
                raise BrokerError("No enabled Options trading account has a usable credential.")
            self.active_id = min(self.feeds, key=lambda a: not self.feeds[a].account.demo)
            await self.feeds[self.active_id].start(wait=True)
            for aid, feed in self.feeds.items():
                if aid != self.active_id:
                    await feed.start(wait=False)
        except BaseException:
            await self.close()
            raise

    async def _clear_quotes(self):
        self.generation += 1
        self._quotes.clear()
        streams = self._streams | self._contract_streams
        self._streams.clear()
        self._contract_streams.clear()
        for stream in streams:
            stream.fail(BrokerError("Account selection changed; reopen the stream."))
            with suppress(BrokerError):
                await stream.close()

    async def switch(self, account_id: str):
        async with self._lock:
            if account_id not in self.feeds:
                raise BrokerError("No authorised trading session for that account.")
            if self.active_id == account_id and self.feeds[account_id].status == "live":
                return
            # Re-authorise the selected token / obtain a new OTP. Commit selection only
            # after the new account is reconciled; never send orders on the prior socket.
            await self.feeds[account_id].start(wait=True)
            await self._clear_quotes()
            self.active_id = account_id
            self.changed()

    def snapshot(self) -> Json:
        feed = self.feeds.get(self.active_id)
        return {
            "active": self.active_id,
            "accounts": [
                {
                    "id": aid,
                    "currency": a.currency,
                    "kind": "demo" if a.demo else ("real" if a.demo is False else "unknown"),
                    "balance": a.balance,
                    "selectable": aid in self.feeds,
                    "status": self.feeds[aid].status if aid in self.feeds else "view only",
                    "error": self.feeds[aid].error if aid in self.feeds else None,
                }
                for aid, a in self.identity.accounts.items()
            ],
            "positions": list(feed.positions.values()) if feed else [],
            "transactions": list(reversed(feed.activity.values())) if feed else [],
            "ping_ms": round(feed.ping_ms, 1) if feed and feed.ping_ms is not None else None,
            "orders_uncertain": self.active_id in self._uncertain_accounts,
        }

    def _context(self) -> tuple[AccountFeed, Wire]:
        feed = self.feeds.get(self.active_id)
        if not feed or feed.status != "live" or not feed.wire or feed.wire.closed.is_set():
            raise Disconnected()
        return feed, feed.wire

    def owns_current_quote(self, quote: Proposal) -> bool:
        """Read-only provenance check; neither consumes a quote nor authorises a purchase."""
        feed = self.feeds.get(self.active_id)
        return bool(
            not self._lock.locked()
            and feed
            and feed.wire
            and feed.status == "live"
            and not feed.wire.closed.is_set()
            and self._quotes.get(quote.id) is quote
            and quote.account_id == self.active_id
            and quote.currency == feed.account.currency
            and quote.generation == self.generation
            and quote.connection is feed.wire.epoch
        )

    @property
    def orders_uncertain(self) -> bool:
        return self.active_id in self._uncertain_accounts

    async def discover_notouch(self) -> Json:
        feed, wire = self._context()
        symbols = await wire.request({"active_symbols": "brief", "contract_type": ["NOTOUCH"]})
        key = "symbol" if self.cfg.deriv_mode == "v3" else "underlying_symbol"
        names = [s[key] for s in symbols if not s.get("is_trading_suspended")]
        contracts, errors = {}, {}

        async def scan(name):
            msg = {"contracts_for": name}
            if self.cfg.deriv_mode == "v3":
                msg["currency"] = feed.account.currency
            try:
                rows = (await wire.request(msg))["available"]
                valid = [r for r in rows if r.get("contract_type") == "NOTOUCH"]
                if valid:
                    contracts[name] = valid
            except BrokerError as exc:
                errors[name] = exc.code

        for i in range(0, len(names), 4):
            await asyncio.gather(*(scan(n) for n in names[i : i + 4]))
        if self._context()[1] is not wire:
            raise BrokerError("Account changed during discovery.")
        return {"contracts": contracts, "errors": errors}

    def _remember(self, spec, row, feed, wire, generation, currency) -> Proposal:
        if generation != self.generation or self._context()[1] is not wire:
            raise BrokerError("Quote from a superseded connection.")
        if currency != feed.account.currency:
            raise BrokerError("Account currency changed while pricing.")
        ask, payout = money(row.get("ask_price")), money(row.get("payout"))
        if (
            not isinstance(row.get("id"), str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", row["id"])
            or min(ask, payout) <= 0
        ):
            raise BrokerError("Non-executable proposal.")
        q = Proposal(
            row["id"],
            feed.account.id,
            spec,
            ask,
            payout,
            row.get("spot_time"),
            time.monotonic(),
            generation,
            wire.epoch,
            money(row["spot"]) if row.get("spot") is not None else None,
            row.get("date_start"),
            row.get("date_expiry"),
            currency,
        )
        self._quotes[q.id] = q
        self._quotes.move_to_end(q.id)
        while len(self._quotes) > 512:
            self._quotes.popitem(last=False)
        return q

    async def proposal(self, spec: NoTouchSpec) -> Proposal:
        feed, wire = self._context()
        generation = self.generation
        request = spec.message(feed.account, self.cfg.deriv_mode)
        row = await wire.request(request)
        return self._remember(spec, row, feed, wire, generation, request["currency"])

    @asynccontextmanager
    async def _observe(self, build, project, *, latest_only):
        pool = self._streams if latest_only else self._contract_streams
        limit = self.cfg.max_proposal_streams if latest_only else 16
        queue = asyncio.Queue(maxsize=1 if latest_only else 256)
        ended = False

        def fail(error):
            nonlocal ended
            ended = True
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(error)

        async with self._lock:
            feed, wire = self._context()
            gen = self.generation
            if len(pool) >= limit:
                raise BrokerError("Concurrent subscription budget reached.")

            def update(row):
                if ended:
                    return
                if queue.full():
                    if not latest_only:
                        fail(
                            BrokerError(
                                "Contract consumer fell behind; reconcile before continuing.",
                                "StreamGap",
                            )
                        )
                        return
                    queue.get_nowait()
                try:
                    queue.put_nowait(project(row, feed, wire, gen))
                except BrokerError as err:
                    fail(err)

            stream = await wire.subscribe(build(feed), update, fail)
            pool.add(stream)
        try:
            await stream.wait_first()

            async def values():
                while True:
                    item = await queue.get()
                    if isinstance(item, BrokerError):
                        raise item
                    yield item

            yield values()
        finally:
            pool.discard(stream)
            await stream.close()

    @asynccontextmanager
    async def stream_proposals(self, spec: NoTouchSpec) -> AsyncIterator[AsyncIterator[Proposal]]:
        """One bounded latest-quote iterator per cell. Multiple contexts run concurrently."""
        currency = None

        def build(feed):
            nonlocal currency
            msg = spec.message(feed.account, self.cfg.deriv_mode)
            currency = msg["currency"]
            return msg

        async with self._observe(
            build,
            lambda r, f, w, g: self._remember(spec, r, f, w, g, currency),
            latest_only=True,
        ) as updates:
            yield updates

    @asynccontextmanager
    async def contract_updates(
        self, account_id: str, contract_id: int
    ) -> AsyncIterator[AsyncIterator[Json]]:
        """Ordered POC frames for one NOTOUCH position. Overflow/disconnect is an explicit gap."""

        def request(feed):
            if feed.account.id != account_id or type(contract_id) is not int or contract_id <= 0:
                raise BrokerError("Invalid contract observation context.")
            return {"proposal_open_contract": 1, "contract_id": contract_id}

        def verified(row, feed, wire, generation):
            if (
                generation != self.generation
                or self._context()[1] is not wire
                or row.get("contract_id") != contract_id
                or row.get("contract_type") != "NOTOUCH"
            ):
                raise BrokerError("Contract update does not match requested NOTOUCH position.")
            return row

        async with self._observe(request, verified, latest_only=False) as updates:
            yield updates

    def _guard(self, feed, wire):
        if self._context()[1] is not wire or self.active_id != feed.account.id:
            raise BrokerError("Execution context changed.")
        if self.cfg.execution_mode == "off" or (
            not feed.account.demo and self.cfg.execution_mode != "real"
        ):
            raise BrokerError("Execution is disabled for this account.")
        if feed.account.id in self._uncertain_accounts:
            raise OrderUncertain()
        if "trade" not in feed.account.scopes:
            raise BrokerError("Token lacks trade scope.")
        if self.identity.expires is not None and time.monotonic() >= self.identity.expires:
            raise BrokerError("Token expired.", "InvalidToken")
        if (
            feed.ping_ms is None
            or feed.ping_ms >= self.cfg.max_ping_ms
            or time.monotonic() - feed.last_ping > 35
        ):
            raise BrokerError("Deriv latency gate is closed.")

    async def _order(self, feed, wire, payload, guard):
        attempted = False

        def before_send():
            nonlocal attempted
            guard()
            attempted = True

        try:
            ack = await wire.request(payload, guard=before_send)
            if (
                not isinstance(ack, dict)
                or type(ack.get("contract_id")) is not int
                or ack["contract_id"] <= 0
                or ("sell" in payload and payload["sell"] != ack["contract_id"])
            ):
                raise BrokerError("Malformed order acknowledgement.", "ProtocolError")
            return ack
        except (BrokerError, asyncio.CancelledError) as err:
            if attempted and (
                isinstance(err, asyncio.CancelledError)
                or err.code in {"Timeout", "Disconnected", "ProtocolError"}
            ):
                self._uncertain_accounts.add(feed.account.id)
                wire.abort()  # reconnect + reconcile; never replay the buy/sell
                if isinstance(err, BrokerError):
                    raise OrderUncertain() from None
            raise

    async def buy(self, quote: Proposal, *, before_send=None) -> Json:
        async with self._lock:
            feed, wire = self._context()

            def guard():
                self._guard(feed, wire)
                if (
                    self._quotes.get(quote.id) is not quote
                    or quote.connection is not wire.epoch
                    or quote.generation != self.generation
                    or quote.account_id != self.active_id
                    or quote.currency != feed.account.currency
                ):
                    raise BrokerError("Unknown, consumed or wrong-account NOTOUCH quote.")
                ttl = self.cfg.quote_ttl_s
                if (
                    time.monotonic() - quote.received > ttl
                    or quote.spot_time is None
                    or not -1 <= time.time() - int(quote.spot_time) <= ttl
                    or (quote.spec.date_expiry and quote.spec.date_expiry <= time.time())
                ):
                    raise BrokerError("Stale proposal or missing spot timestamp.")
                if quote.ask > min(
                    self.cfg.max_stake, quote.spec.stake, money(feed.account.balance)
                ):
                    raise BrokerError("Quote exceeds stake or available funds.")
                if before_send:
                    before_send()
                del self._quotes[quote.id]

            return await self._order(feed, wire, {"buy": quote.id, "price": quote.ask}, guard)

    async def sell(
        self,
        account_id: str,
        contract_id: int,
        min_price: Decimal = Decimal(0),
        *,
        before_send=None,
        verify_mark=None,
    ) -> Json:
        async with self._lock:
            feed, wire = self._context()
            self._guard(feed, wire)
            price = money(min_price)
            if (
                account_id != self.active_id
                or type(contract_id) is not int
                or contract_id <= 0
                or price < 0
            ):
                raise BrokerError("Invalid sell account, contract or minimum price.")
            row = await wire.request({"proposal_open_contract": 1, "contract_id": contract_id})
            if (
                row.get("contract_id") != contract_id
                or row.get("contract_type") != "NOTOUCH"
                or row.get("is_valid_to_sell") != 1
                or row.get("is_sold") != 0
                or row.get("is_expired") == 1
            ):
                raise BrokerError("Only an open, resellable NOTOUCH contract may be sold.")

            if verify_mark:
                verify_mark(row)

            def guard():
                self._guard(feed, wire)
                if before_send:
                    before_send()
                current = feed.positions.get(str(contract_id), {})
                if (
                    current.get("contract_type") != "NOTOUCH"
                    or current.get("is_valid_to_sell") == 0
                ):
                    raise BrokerError(
                        "Position absent from the active account or no longer sellable."
                    )

            return await self._order(feed, wire, {"sell": contract_id, "price": price}, guard)

    async def close(self):
        async with self._lock:
            await self._clear_quotes()
            await asyncio.gather(*(f.stop() for f in self.feeds.values()))
            self.feeds.clear()
            self.active_id = None
            self.identity.clear()
            self.changed()
