"""One reader per Deriv socket. Correlated RPCs and independently cancellable streams."""

from __future__ import annotations

import asyncio
import itertools
import logging
import re
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any

import simplejson as json
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

Json = dict[str, Any]
LOG = logging.getLogger(__name__)
# The library's DEBUG frame trace can contain authorize payloads and OTP URLs.
_SOCKET_LOG = logging.getLogger("notouch.private.websocket")
_SOCKET_LOG.addHandler(logging.NullHandler())
_SOCKET_LOG.propagate = False
_SOCKET_LOG.disabled = True


class BrokerError(Exception):
    """Safe to display. Never retain raw frames, bearer URLs or provider error bodies."""

    def __init__(self, message: str, code: str = "BrokerError"):
        super().__init__(message)
        self.code = code


class Disconnected(BrokerError):
    def __init__(self):
        super().__init__(
            "Deriv connection lost; account data needs reconciliation.", "Disconnected"
        )


class OrderUncertain(BrokerError):
    def __init__(self):
        super().__init__(
            "Order acknowledgement lost. Check the Deriv statement before re-arming orders.",
            "Uncertain",
        )


class Pacer:
    """Shared send budget. A rate-limit reply slows every socket using this pacer."""

    def __init__(self, requests_per_second: float):
        self.spacing = 1 / requests_per_second
        self.next_send = 0.0
        self.lock = asyncio.Lock()

    async def wait(self):
        async with self.lock:
            while (delay := self.next_send - time.monotonic()) > 0:
                await asyncio.sleep(delay)
            self.next_send = time.monotonic() + self.spacing

    def cool_down(self, seconds=5):
        self.next_send = max(self.next_send, time.monotonic() + seconds)


class Subscription:
    def __init__(self, wire: Wire, req_id: int, kind: str, on_value: Callable, on_error: Callable):
        self.wire, self.req_id, self.kind = wire, req_id, kind
        self.on_value, self.on_error = on_value, on_error
        self.acknowledged = False
        self.stream_id: str | None = None
        self.ready = asyncio.Event()
        self.error: BrokerError | None = None

    def fail(self, error: BrokerError):
        if self.error is None:
            self.error = error
            self.ready.set()
            self.on_error(error)

    async def wait_first(self):
        try:
            await asyncio.wait_for(self.ready.wait(), self.wire.timeout)
        except TimeoutError:
            raise BrokerError("Timed out waiting for Deriv subscription.", "Timeout") from None
        if self.error:
            raise self.error

    async def close(self):
        if self.wire.streams.pop(self.req_id, None) is None:
            return
        sid = self.stream_id
        if sid:
            self.wire.by_stream.pop(sid, None)
            if not self.wire.closed.is_set():
                try:
                    await self.wire.request({"forget": sid})
                except (BrokerError, asyncio.CancelledError):
                    self.wire.abort()  # Don't orphan a paid-for stream on this socket.
                    raise
        elif not self.acknowledged and not self.wire.closed.is_set():
            self.wire.abort()  # No server subscription ID yet; cannot issue a targeted forget.


class Wire:
    def __init__(self, ws, pacer: Pacer, timeout: float):
        self.ws, self.pacer, self.timeout = ws, pacer, timeout
        self.epoch = object()  # quote provenance without exporting a socket capability
        self.sequence = itertools.count(1)
        self.pending: dict[int, tuple[str, asyncio.Future]] = {}
        self.streams: dict[int, Subscription] = {}
        self.by_stream: dict[str, Subscription] = {}
        self.slots = asyncio.Semaphore(16)
        self.closed = asyncio.Event()
        self.reader = asyncio.create_task(self._read(), name="deriv-reader")

    @classmethod
    async def open(cls, url: str, pacer: Pacer, timeout: float) -> Wire:
        try:
            ws = await connect(
                url,
                open_timeout=timeout,
                close_timeout=2,
                ping_interval=20,
                ping_timeout=15,
                max_size=4 * 1024 * 1024,
                proxy=None,
                logger=_SOCKET_LOG,
            )
        except (OSError, ValueError, WebSocketException):
            raise Disconnected() from None
        return cls(ws, pacer, timeout)

    def abort(self):
        if self.closed.is_set():
            return
        self.closed.set()
        for _, future in self.pending.values():
            if not future.done():
                future.set_exception(Disconnected())
        for stream in tuple(self.streams.values()):
            stream.fail(Disconnected())

    async def _read(self):
        try:
            async for raw in self.ws:
                frame = json.loads(raw, use_decimal=True)
                rid = frame.get("req_id", (frame.get("echo_req") or {}).get("req_id"))
                kind = frame.get("msg_type")
                sid = (frame.get("subscription") or {}).get("id")
                stream = self.streams.get(rid) or self.by_stream.get(sid)
                rpc = self.pending.get(rid)
                error = None
                if "error" in frame:
                    code = str(frame["error"].get("code", "Rejected"))
                    code = code if re.fullmatch(r"[A-Za-z]{1,64}", code) else "Rejected"
                    error = BrokerError(f"Deriv rejected the request ({code}).", code)
                    if code in {"RateLimit", "TooManyRequests"}:
                        self.pacer.cool_down()
                if rpc and not rpc[1].done():
                    expected, fut = rpc
                    if error:
                        fut.set_exception(error)
                    elif kind != expected or kind not in frame:
                        fut.set_exception(
                            BrokerError("Unexpected Deriv response.", "ProtocolError")
                        )
                    else:
                        fut.set_result(
                            frame[kind]
                        )  # never forward echo_req (may contain authorize)
                elif stream:
                    stream.acknowledged = True
                    if error:
                        stream.fail(error)
                    elif kind == stream.kind and not stream.error:
                        if sid:
                            stream.stream_id = sid
                            self.by_stream[sid] = stream
                        if kind in frame:
                            stream.on_value(frame[kind])
                        stream.ready.set()
        except Exception as exc:  # noqa: BLE001 -- isolate decoder/reducer errors, including secret-bearing frames
            LOG.warning("Closing Deriv feed after %s", type(exc).__name__)
        finally:
            self.abort()

    async def _send(self, payload: Json, rid: int, guard: Callable | None):
        await self.pacer.wait()
        if self.closed.is_set():
            raise Disconnected()
        if guard is not None:
            guard()  # After pacing, immediately before writing to the socket.
        try:
            await self.ws.send(
                json.dumps({**payload, "req_id": rid}, use_decimal=True, allow_nan=False)
            )
        except (OSError, WebSocketException, RuntimeError):
            self.abort()
            raise Disconnected() from None

    async def request(self, payload: Json, *, guard: Callable | None = None):
        kind = next(iter(payload))
        rid = next(self.sequence)
        async with self.slots:
            future = asyncio.get_running_loop().create_future()
            self.pending[rid] = kind, future
            try:
                async with asyncio.timeout(self.timeout):
                    await self._send(payload, rid, guard)
                    return await future
            except TimeoutError:
                raise BrokerError("Deriv request timed out.", "Timeout") from None
            finally:
                self.pending.pop(rid, None)
                if not future.done():
                    future.cancel()
                elif not future.cancelled():
                    future.exception()  # also consume disconnects concurrent with a failed send

    async def subscribe(
        self, payload: Json, on_value: Callable, on_error: Callable
    ) -> Subscription:
        rid = next(self.sequence)
        kind = next(iter(payload))
        stream = Subscription(self, rid, "tick" if kind == "ticks" else kind, on_value, on_error)
        self.streams[rid] = stream
        try:
            async with asyncio.timeout(self.timeout):
                await self._send({**payload, "subscribe": 1}, rid, None)
        except BaseException:
            self.streams.pop(rid, None)
            self.abort()
            raise
        return stream

    async def close(self):
        self.abort()
        self.reader.cancel()
        with suppress(asyncio.CancelledError):
            await self.reader
        await self.ws.close()
        self.by_stream.clear()
        self.streams.clear()
