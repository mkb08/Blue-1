"""Meridian M5: evidence debate and the single, explicitly armed order owner.

A Panel, a chat response or a browser payload is never an order capability. The
live feed supplies original session-owned proposals and revocable segment checks.
"""

from __future__ import annotations

import asyncio
import hmac
import time
from dataclasses import dataclass
from decimal import Decimal

from agent_risk import AgentPolicy, inspect_account, kelly_cap
from agents_notouch import BINDING_ROLES, Panel, review_position
from deriv_wire import BrokerError, OrderUncertain
from research_store import digest, pack
from terminal_projection import frame_view
from window_clock_and_matrix import duration, quantity, signed, window_start


@dataclass(frozen=True, slots=True)
class Ruling:
    posture: str
    reason: str
    blockers: tuple[int, ...]
    support: int
    dissent: int
    abstain: int
    turns: tuple[tuple[int, str, str], ...]

    def public(self):
        return {
            "posture": self.posture,
            "reason": self.reason,
            "blockers": self.blockers,
            "support": self.support,
            "dissent": self.dissent,
            "abstain": self.abstain,
            "turns": [{"agent": a, "stage": s, "text": t} for a, s, t in self.turns],
        }


def deliberate(x, panel: Panel) -> Ruling:
    c = x.subject
    px = c.price if c else None
    if (
        tuple(o.agent for o in panel.opinions) != tuple(range(1, 21))
        or panel.symbol != x.symbol
        or panel.epoch != x.epoch
        or (panel.model_version, panel.model_hash, panel.plan_hash)
        != (x.model_id, x.model_hash, x.plan_hash)
        or (panel.window, panel.phase, panel.frame_id) != (x.clock.start, x.clock.phase, x.frame_id)
        or (panel.signal_id, panel.tenor, panel.offset, panel.quote_row)
        != (
            c.id if c else None,
            c.tenor if c else None,
            signed(c.offset) if c else None,
            px.row_id if px else None,
        )
    ):
        raise ValueError("Council evidence and roll call do not match")
    ballots = panel.opinions[:-1]
    arb = panel.opinions[-1]
    blocked = tuple(
        o.agent
        for o in ballots
        if o.status == "veto" or o.agent in BINDING_ROLES and o.status != "support"
    )
    support = sum(o.status == "support" for o in ballots)
    against = sum(o.status in ("oppose", "veto") for o in ballots)
    missing = sum(o.status == "abstain" for o in ballots)
    p = ballots[3].p_survive
    stress = ballots[12].metrics().get("stressed_ev")
    history = ballots[13].metrics()
    proposal = (f"{c.tenor} at {signed(c.offset)}. " if c else "") + (
        f"The observed ask is {px.ask} {px.currency} for a total payout of {px.payout}."
        if px
        else "No comparable executable terms are in evidence."
    )
    thesis = (
        f"The first-passage benchmark gives {p:.1%} survival. It is not a calibrated lower bound."
        if p is not None
        else "No usable path forecast for this second."
    )
    challenge = (
        f"After an adverse tick and volatility stress, net EV is {stress:+.3f} {px.currency}."
        if stress is not None and px
        else "An unpriced or incomplete path cannot clear the stress test."
    )
    reply = (
        f"The verifier found {history.get('windows', 0)} comparable windows ({history.get('effective_windows', 0):.1f} block-effective). "
        + (
            "The lower bound clears current terms."
            if ballots[13].status == "support"
            else "Historical clearance is not established."
        )
    )
    if not x.clock.candidate:
        reason = "opening_recon"
    elif not x.clock.entry_gate:
        reason = "expiry_guard"
    elif x.frame.quality != "ok" or x.gaps:
        reason = "incomplete_feed"
    elif not px:
        reason = "no_valid_price"
    elif c.veto or not c.eligible:
        reason = c.veto or "ineligible"
    elif blocked or arb.status != "support" or not arb.metrics().get("eligible_for_debate"):
        reason = "binding_gates"
    elif c != x.best or ballots[2].metrics().get("leader") != x.symbol:
        reason = "not_leading_candidate"
    elif c.lower_ev is None or c.lower_ev < 0.02 * float(px.ask):
        reason = "edge_margin"
    elif support < 6 or support < 2 * against:
        reason = "insufficient_consensus"
    else:
        reason = "consensus_reached"
    posture = (
        "qualified"
        if reason == "consensus_reached"
        else "observe"
        if not x.clock.candidate
        else "stand_aside"
    )
    close = (
        "Motion qualifies for a separate execution check."
        if posture == "qualified"
        else "No entry: " + reason.replace("_", " ") + "."
    )
    return Ruling(
        posture,
        reason,
        blocked,
        support,
        against,
        missing,
        (
            (5, "Motion", proposal),
            (4, "Thesis", thesis),
            (13, "Challenge", challenge),
            (14, "Verification", reply),
            (20, "Ruling", close),
        ),
    )


DDL = """
CREATE TABLE IF NOT EXISTS council_rounds(
    signal INTEGER NOT NULL REFERENCES signals(id),snapshot TEXT NOT NULL,at REAL NOT NULL,
    posture TEXT NOT NULL,reason TEXT NOT NULL,receipt TEXT NOT NULL,debate TEXT NOT NULL,
    PRIMARY KEY(signal,snapshot));
CREATE TABLE IF NOT EXISTS council_intents(
    id INTEGER PRIMARY KEY, owner TEXT NOT NULL,action TEXT NOT NULL CHECK(action IN ('buy','sell')),
    slot TEXT NOT NULL,at REAL NOT NULL,state TEXT NOT NULL CHECK(state IN ('pending','uncertain','rejected','ack')),
    amount TEXT NOT NULL,currency TEXT NOT NULL,signal INTEGER REFERENCES signals(id),ref TEXT,
    UNIQUE(owner,action,slot));
CREATE INDEX IF NOT EXISTS council_risk ON council_intents(owner,at);
"""


class OrderBook:
    """Private, single-writer outbox. Reserve before sending; a crash is not a rejection."""

    def __init__(self, store, account):
        self.store = store
        self.db = store.db
        owner = self.owner = store.pseudonym(account)
        old = store.meta("meridian_owner")
        if (old is not None and old != owner) or (
            old is None and self.db.execute("SELECT 1 FROM ingest LIMIT 1").fetchone()
        ):
            raise ValueError("Refusing to adopt a populated research or other-account ledger")
        self.db.executescript(DDL)
        with self.db:
            store.set_meta("meridian_owner", owner)

    def note(self, panel, at, ruling):
        if panel.signal_id is None:
            return "recon"
        with self.db:
            row = self.db.execute(
                "SELECT state FROM agent_rounds WHERE signal=? AND snapshot=? AND at=?",
                (panel.signal_id, panel.fingerprint, at),
            ).fetchone()
            status = row[0] if row else "uncredited"
            wrote = self.db.execute(
                "INSERT OR IGNORE INTO council_rounds VALUES(?,?,?,?,?,?,?)",
                (
                    panel.signal_id,
                    panel.fingerprint,
                    at,
                    ruling.posture,
                    ruling.reason,
                    status,
                    pack(ruling.public()),
                ),
            )
        return status if wrote.rowcount else "already_reviewed"

    def clear(self, account):
        if self.store.pseudonym(account) != self.owner:
            raise BrokerError("Worker account changed.", "AccountChanged")
        if self.store.meta("quarantined"):
            raise BrokerError("Research ledger is quarantined.", "Quarantined")
        if self.db.execute(
            "SELECT 1 FROM council_intents WHERE owner=? AND state IN ('pending','uncertain')",
            (self.owner,),
        ).fetchone():
            raise OrderUncertain()

    def _reserve(self, action, slot, at, amount, currency, signal, ref=None):
        if self.db.execute(
            "SELECT 1 FROM council_intents WHERE owner=? AND action=? AND slot=?",
            (self.owner, action, slot),
        ).fetchone():
            raise BrokerError("This decision was already reserved.", "AlreadyReserved")
        return self.db.execute(
            "INSERT INTO council_intents(owner,action,slot,at,state,amount,currency,signal,ref) VALUES(?,?,?,?,'pending',?,?,?,?)",
            (self.owner, action, slot, at, str(amount), currency, signal, ref),
        ).lastrowid

    def reserve_entry(self, panel, q, origin, at, cap):
        with self.db:
            self.clear(q.account_id)
            # The original private quote and the actual writer-graded receipt, not a
            # copy of its terms or an earlier on-time review of the same signal.
            proven = self.db.execute(
                """SELECT 1 FROM council_rounds r JOIN signals s ON s.id=r.signal
              JOIN quotes q ON q.id=s.quote LEFT JOIN decisions d ON d.signal=s.id
              WHERE r.signal=? AND r.snapshot=? AND r.at=? AND r.posture='qualified' AND r.receipt='on_time'
              AND s.eligible=1 AND s.veto IS NULL AND d.signal IS NULL AND q.id=? AND q.broker_id=? AND q.origin=? AND q.currency=?""",
                (panel.signal_id, panel.fingerprint, at, panel.quote_row, q.id, origin, q.currency),
            ).fetchone()
            if not proven:
                raise BrokerError("Private quote/receipt provenance failed.", "NoProof")
            if self.db.execute(
                """SELECT 1 FROM council_intents i LEFT JOIN contracts c ON c.ref=i.ref
              WHERE i.owner=? AND i.action='buy' AND i.state='ack' AND (c.status IS NULL OR c.status='open')""",
                (self.owner,),
            ).fetchone():
                raise BrokerError("A prior purchase is not closed.", "Exposure")
            spent = sum(
                (
                    quantity(r[0])
                    for r in self.db.execute(
                        "SELECT amount FROM council_intents WHERE owner=? AND currency=? AND action='buy' AND at>=?",
                        (self.owner, q.currency, at - at % 86400),
                    )
                ),
                Decimal(0),
            )
            amount = q.ask + self.store.plan.cost
            if spent + amount > cap:
                raise BrokerError("Daily gross risk budget reached.", "DailyBudget")
            return self._reserve("buy", str(panel.window), at, amount, q.currency, panel.signal_id)

    def reserve_exit(self, account, ref, at, bid):
        with self.db:
            self.clear(account)
            # Only an officially linked, still-open, acknowledged purchase. An
            # identical mark repeated later cannot be used to retry an order.
            mark = self.db.execute(
                """SELECT m.key,m.bid,c.currency,i.signal FROM council_intents i
              JOIN contracts c ON c.ref=i.ref AND c.signal=i.signal AND c.owner=i.owner
              JOIN contract_updates m ON m.ref=c.ref
              WHERE i.owner=? AND i.ref=? AND i.action='buy' AND i.state='ack' AND c.status='open'
              AND m.at=? AND m.sellable=1 AND m.id=(SELECT max(id) FROM contract_updates WHERE ref=i.ref)
              AND NOT EXISTS(SELECT 1 FROM council_intents j WHERE j.ref=i.ref AND j.action='sell' AND j.state='ack')""",
                (self.owner, ref, at),
            ).fetchone()
            if not mark or mark["bid"] is None or quantity(mark["bid"]) != bid:
                raise BrokerError("Mark or managed contract not confirmed.", "NotManaged")
            return self._reserve(
                "sell", mark["key"], at, Decimal(0), mark["currency"], mark["signal"], ref
            )

    def finish(self, key, state, ref=None):
        with self.db:
            if not self.db.execute(
                "UPDATE council_intents SET state=?,ref=coalesce(?,ref) WHERE id=? AND state='pending'",
                (state, ref, key),
            ).rowcount:
                raise RuntimeError("Reservation vanished; reconcile before reuse")

    def known(self):
        return {
            r["ref"]: {
                "epoch": r["epoch"],
                "tenor": r["tenor"],
                "offset": r["offset"],
                "symbol": r["symbol"],
                "currency": r["currency"],
                "ask": r["ask"],
                "payout": r["payout"],
            }
            for r in self.db.execute(
                "SELECT i.ref,f.epoch,s.tenor,s.offset,s.symbol,i.currency,q.ask,q.payout FROM council_intents i JOIN signals s ON s.id=i.signal JOIN features f ON f.id=s.frame JOIN quotes q ON q.id=s.quote LEFT JOIN contracts c ON c.ref=i.ref WHERE i.action='buy' AND i.state='ack' AND i.owner=? AND (c.status IS NULL OR c.status='open')",
                (self.owner,),
            )
        }


@dataclass(frozen=True, slots=True)
class Grant:
    account: str
    generation: int
    connection: object
    expires: float
    model: str
    window: int
    issued: float


class WarRoomCouncil:
    """Single-operator worker. Segment hooks are never installed by the research CLI."""

    def __init__(self, writer, session, cfg, publish, *, authority, read_pin=None):
        self.writer = writer
        self.session = session
        self.cfg = cfg
        self.publish = publish
        self.grant = None
        self.book = None
        self.links = {}
        self.serial = asyncio.Lock()
        self.audit = []
        self.last_panel = None
        self.segment = None
        self.segment_number = 0
        self.active = False
        self.authority = authority
        self.read_pin = read_pin or (lambda: self.cfg.meridian_model_hash)

    async def initialise(self):
        self.book = await self.writer.call(OrderBook, self.writer.store, self.session.active_id)
        self.links = await self.writer.call(self.book.known)
        # The salt is used only for the same opaque join as DataCollector._contract.
        key = bytes.fromhex(await self.writer.call(self.writer.store.meta, "salt"))
        self.ref = lambda aid, cid: hmac.new(key, pack((aid, cid)).encode(), "sha256").hexdigest()
        self.active = True

    def message(self, kind, text):
        self.audit = (self.audit + [{"at": time.time(), "kind": kind, "text": text}])[-48:]
        self.publish()

    def disarm(self, reason="Operator disarmed execution."):
        if self.grant:
            self.grant = None
            self.message("disarmed", reason)

    def bind(self, segment):
        self.disarm("Market data connection changed.")
        self.segment = segment
        self.segment_number += 1
        self.last_panel = None

    def unbind(self, segment):
        if self.segment is segment:
            self.segment = None
            self.disarm("Market data connection ended.")
            self.last_panel = None
            self.publish()

    async def arm(self, confirmation, *, before_grant=None):
        if not self.active:
            raise BrokerError("Worker is not observing.")
        s = self.session
        await self.writer.call(self.book.clear, s.active_id)
        feed = s.feeds.get(s.active_id)
        try:
            pin = await asyncio.to_thread(self.read_pin)
        except OSError:
            raise BrokerError("Cannot read the local model approval.") from None
        if (
            not self.active
            or not self.authority()
            or not self.segment
            or not self.segment.alive()
            or s.active_id not in self.cfg.meridian_accounts
            or not feed
            or feed.status != "live"
            or not feed.wire
            or s.orders_uncertain
        ):
            raise BrokerError("A reconciled, allowlisted operator session is required.")
        kind = (
            "DEMO"
            if feed.account.demo is True
            else "REAL"
            if feed.account.demo is False
            else "UNKNOWN"
        )
        if (
            not self.last_panel
            or window_start(int(self.segment.now())) != self.last_panel.window
            or not 0 <= self.segment.now() - self.last_panel.epoch <= self.writer.plan.max_gap_s
        ):
            raise BrokerError("A fresh panel from the current live M5 window is required.")
        if not pin or pin != self.last_panel.model_hash:
            raise BrokerError(
                "No matching local model approval. Review the live model in Learning journal before supplying its hash on the worker.",
                "ModelNotApproved",
            )
        if (
            feed.wire.closed.is_set()
            or not s.identity.selectable(s.active_id)
            or (s.identity.expires is not None and time.monotonic() >= s.identity.expires)
            or feed.ping_ms is None
            or not 0 <= feed.ping_ms < min(100, self.cfg.max_ping_ms)
            or not 0 <= time.monotonic() - feed.last_ping <= 35
        ):
            raise BrokerError("A fresh account attestation is required.", "AccountNotReady")
        if (
            self.cfg.execution_mode == "off"
            or kind == "UNKNOWN"
            or (kind == "REAL" and self.cfg.execution_mode != "real")
            or "trade" not in feed.account.scopes
        ):
            raise BrokerError("Execution is disabled for this account.")
        if confirmation != f"ARM {kind} {s.active_id}":
            raise BrokerError("Confirmation does not match the selected account.")
        if before_grant is not None:
            before_grant()  # after both awaits, immediately before issuing any authority
        self.grant = Grant(
            s.active_id,
            s.generation,
            feed.wire.epoch,
            time.monotonic() + self.cfg.meridian_arm_s,
            pin,
            self.last_panel.window,
            self.segment.now(),
        )
        self.message("armed", "Time-limited account grant issued.")

    def armed(self):
        g = self.grant
        s = self.session
        f = s.feeds.get(s.active_id)
        return bool(
            self.active
            and self.authority()
            and g
            and self.segment
            and self.segment.alive()
            and window_start(int(self.segment.now())) == g.window
            and time.monotonic() < g.expires
            and s.active_id == g.account
            and s.generation == g.generation
            and f
            and f.wire
            and f.wire.epoch is g.connection
            and not f.wire.closed.is_set()
            and f.status == "live"
            and not s.orders_uncertain
            and (s.identity.expires is None or time.monotonic() < s.identity.expires)
        )

    def fence(self, g, segment, symbol, cutoff):
        if (
            not self.armed()
            or self.grant is not g
            or self.segment is not segment
            or not segment.current(symbol, cutoff)
        ):
            raise BrokerError("Session, authority or market receipt changed.", "FenceClosed")
        f = self.session.feeds[g.account]
        if (
            f.ping_ms is None
            or not 0 <= f.ping_ms < min(100, self.cfg.max_ping_ms)
            or not 0 <= time.monotonic() - f.last_ping <= 35
        ):
            raise BrokerError("Account latency changed.", "LatencyGate")

    def link(self, aid, row):
        cid = row.get("contract_id")
        origin = self.links.get(self.ref(aid, cid)) if type(cid) is int else None
        if not origin:
            return None
        start = row.get("purchase_time", row.get("date_start"))
        entry = row.get("entry_spot", row.get("entry_tick"))
        barrier = row.get("barrier")
        epoch = origin["epoch"]
        kind, n = duration(origin["tenor"], epoch % 300)
        if (
            row.get("contract_type") != "NOTOUCH"
            or row.get("buy_price") is None
            or quantity(row["buy_price"]) != quantity(origin["ask"])
            or row.get("payout") is None
            or quantity(row["payout"]) != quantity(origin["payout"])
            or origin["currency"] != row.get("currency")
            or origin["symbol"] != (row.get("underlying_symbol") or row.get("underlying"))
            or type(start) is not int
            or not 0 <= start - epoch <= self.writer.plan.quote_ttl_s
            or start // 300 != epoch // 300
            or entry is None
            or barrier is None
            or quantity(barrier) - quantity(entry) != quantity(origin["offset"])
            or (kind == "ticks" and row.get("tick_count") != n)
            or (kind == "seconds" and row.get("date_expiry", row.get("expiry_time")) != epoch + n)
        ):
            return None
        return {k: origin[k] for k in ("epoch", "tenor", "offset")}

    async def send(self, key, action, await_order, aid):
        try:
            ack = await await_order()
        except (OrderUncertain, asyncio.CancelledError):
            self.disarm("Unconfirmed acknowledgement. Reconcile against the broker statement.")
            await self.writer.call(self.book.finish, key, "uncertain")
            raise
        except BrokerError:
            await self.writer.call(self.book.finish, key, "rejected")
            raise
        ref = self.ref(aid, ack["contract_id"])
        await self.writer.call(self.book.finish, key, "ack", ref)
        self.message(action, "Deriv acknowledged the " + action + " request.")
        return ack

    async def round(self, x, panel, q, at, segment, lessons=None):

        initial_grant = self.grant
        ruling = deliberate(x, panel)
        accepted = await self.writer.call(self.book.note, panel, at, ruling)
        if self.segment is not segment or not segment.alive():
            return None
        self.last_panel = panel
        self.publish(dict(frame_view(x, panel, ruling), receipt=accepted, learning=lessons or []))
        if self.grant and (not self.armed() or panel.model_hash != self.grant.model):
            self.disarm("Grant, model or connection no longer current.")
        if (
            not self.armed()
            or self.grant is not initial_grant
            or self.grant.issued > x.epoch
            or ruling.posture != "qualified"
            or accepted != "on_time"
            or panel.policy_hash != digest(AgentPolicy().model_dump_json())
            or q is None
            or self.serial.locked()
        ):
            return None
        async with self.serial:
            g = self.grant
            c = x.subject
            s = self.session
            policy = AgentPolicy()
            px = c.price
            try:
                self.fence(g, segment, x.symbol, x.epoch)
                a = inspect_account(x, s, q)
                if a.reason != "bound_and_fresh" or a.capital_fault or a.exposure != 0:
                    return None

                # A just-received unmatched account transaction can precede the POC
                # and even the balance message. Fence the whole activity revision.
                before = s.feeds[g.account].risk_revision

                def check():
                    self.fence(g, segment, x.symbol, x.epoch)
                    f = s.feeds[g.account]
                    now = time.time()
                    if (
                        f.positions
                        or f.risk_revision != before
                        or not segment.stable(x.epoch)
                        or quantity(f.account.balance) != a.cash
                        or not x.epoch <= now < x.epoch + 1
                        or not x.epoch <= segment.now() < x.epoch + 1
                        or q.spot_time is None
                        or not 0 <= now - q.spot_time <= min(x.plan.quote_ttl_s, s.cfg.quote_ttl_s)
                        or time.monotonic() - q.received
                        > min(x.plan.quote_ttl_s, s.cfg.quote_ttl_s)
                    ):
                        raise BrokerError(
                            "Entry evidence expired or cash/exposure changed.", "EntryExpired"
                        )
                    _, cap = kelly_cap(px.ask, px.payout, x.plan.cost, c.lower, policy, a)
                    if px.ask > cap:
                        raise BrokerError("Conservative size is zero.", "CapitalGate")

                check()
                key = await self.writer.call(
                    self.book.reserve_entry,
                    panel,
                    q,
                    ("demo" if s.feeds[g.account].account.demo else "real")
                    + ("_v3" if s.cfg.deriv_mode == "v3" else "_options"),
                    at,
                    self.cfg.meridian_daily_cap,
                )
                ack = await self.send(key, "buy", lambda: s.buy(q, before_send=check), g.account)
                cid = ack["contract_id"]
                self.links[self.ref(g.account, cid)] = {
                    "epoch": x.epoch,
                    "tenor": c.tenor,
                    "offset": signed(c.offset),
                    "currency": px.currency,
                    "ask": str(px.ask),
                    "payout": str(px.payout),
                    "symbol": x.symbol,
                }
                return cid
            except BrokerError as err:
                self.message("blocked", err.code)
                return None

    async def mark(self, aid, row, at, segment, current_mark):
        cid = row["contract_id"]
        symbol = row.get("underlying_symbol") or row.get("underlying")
        ref = self.ref(aid, cid)
        if row.get("status") != "open":
            self.links.pop(ref, None)
            return
        if (
            not self.armed()
            or self.grant.issued > at
            or aid != self.grant.account
            or not self.link(aid, row)
            or self.serial.locked()
        ):
            return
        async with self.serial:
            g = self.grant
            ttl = self.writer.plan.quote_ttl_s
            try:
                finding = await self.writer.call(
                    review_position, self.writer.store, symbol, ref, at
                )
                if finding.reason != "review_early_sale":
                    return
                bid = quantity(finding.metrics()["observed_bid"])
                t = row["current_spot_time"]
                if bid <= 0:
                    return

                feed = self.session.feeds[aid]
                before = feed.risk_revision

                def check():
                    self.fence(g, segment, symbol, at)
                    mirrored = feed.positions.get(str(cid), {})
                    if (
                        mirrored.get("contract_type") != "NOTOUCH"
                        or mirrored.get("status") not in ("open", None)
                        or mirrored.get("is_sold") == 1
                        or mirrored.get("is_expired") == 1
                        or mirrored.get("is_valid_to_sell") == 0
                        or (mirrored.get("current_spot_time") or 0) > t
                        or (
                            mirrored.get("current_spot_time") == t
                            and any(
                                mirrored.get(k) is None or quantity(mirrored[k]) != quantity(row[k])
                                for k in ("bid_price", "current_spot", "barrier")
                            )
                        )
                    ):
                        raise BrokerError("Mirror conflicts with guardian mark.", "MarkChanged")
                    if (
                        not current_mark()
                        or not segment.stable(at)
                        or feed.risk_revision != before
                        or not 0 <= segment.now() - at <= ttl
                        or not 0 <= time.time() - t <= ttl
                    ):
                        raise BrokerError("A newer mark is required.", "MarkExpired")

                def same_mark(poc):
                    check()
                    if (
                        not self.link(aid, poc)
                        or poc.get("status") != "open"
                        or poc.get("current_spot_time") != t
                        or poc.get("tick_passed") != row.get("tick_passed")
                        or any(
                            poc.get(k) is None or quantity(poc[k]) != quantity(row[k])
                            for k in ("current_spot", "bid_price", "barrier")
                        )
                    ):
                        raise BrokerError("Broker mark changed.", "MarkChanged")

                check()
                key = await self.writer.call(
                    self.book.reserve_exit,
                    aid,
                    ref,
                    at,
                    bid,
                )
                await self.send(
                    key,
                    "sell",
                    lambda: self.session.sell(
                        aid, cid, bid, before_send=check, verify_mark=same_mark
                    ),
                    aid,
                )
            except BrokerError as err:
                self.message("blocked", err.code)
