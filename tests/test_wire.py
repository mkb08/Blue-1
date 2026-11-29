import asyncio
import json

import pytest

from deriv_wire import BrokerError, Disconnected, Pacer, Wire


class Socket:
    def __init__(self):
        self.inbound = asyncio.Queue()
        self.outbound = asyncio.Queue()

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.inbound.get()
        if item is None:
            raise StopAsyncIteration
        return json.dumps(item)

    async def send(self, data):
        self.outbound.put_nowait(json.loads(data))

    async def close(self):
        self.inbound.put_nowait(None)


async def test_out_of_order_responses_and_subscription_id_only_updates():
    ws = Socket()
    wire = Wire(ws, Pacer(1e5), 0.5)
    try:
        foo = asyncio.create_task(wire.request({"time": 1}))
        bar = asyncio.create_task(wire.request({"ping": 1}))
        f, b = await ws.outbound.get(), await ws.outbound.get()
        ws.inbound.put_nowait({"req_id": b["req_id"], "msg_type": "ping", "ping": "pong"})
        assert await bar == "pong" and not foo.done()
        ws.inbound.put_nowait({"req_id": f["req_id"], "msg_type": "time", "time": 100})
        assert await foo == 100
        values = asyncio.Queue()
        s = await wire.subscribe({"proposal": 1}, values.put_nowait, lambda _: None)
        sub = await ws.outbound.get()
        event = {
            "msg_type": "proposal",
            "proposal": {"id": "p"},
            "subscription": {"id": "stream-x"},
        }
        ws.inbound.put_nowait(event | {"req_id": sub["req_id"]})
        await s.wait_first()
        ws.inbound.put_nowait(event | {"proposal": {"id": "q"}})
        assert await values.get() == {"id": "p"} and await values.get() == {"id": "q"}
        forgetting = asyncio.create_task(s.close())
        m = await ws.outbound.get()
        assert m["forget"] == "stream-x"
        ws.inbound.put_nowait({"msg_type": "forget", "forget": 1, "req_id": m["req_id"]})
        await forgetting
        assert not wire.by_stream and not wire.streams
    finally:
        await wire.close()


async def test_timeout_late_reply_and_disconnect_clear_pending():
    ws = Socket()
    wire = Wire(ws, Pacer(1e5), 0.05)
    try:
        with pytest.raises(BrokerError, match="timed out"):
            await wire.request({"time": 1})
        m = await ws.outbound.get()
        ws.inbound.put_nowait({"msg_type": "time", "time": 7, "req_id": m["req_id"]})
        waiter = asyncio.create_task(wire.request({"ping": 1}))
        await ws.outbound.get()
        await ws.close()
        with pytest.raises(Disconnected):
            await waiter
        assert not wire.pending and wire.closed.is_set()
    finally:
        await wire.close()


async def test_switch_during_subscription_handshake_does_not_orphan_a_stream():
    ws = Socket()
    wire = Wire(ws, Pacer(1000), 0.5)
    try:
        s = await wire.subscribe({"proposal": 1}, lambda _: None, lambda _: None)
        s.fail(BrokerError("Account selection changed"))
        await s.close()
        assert wire.closed.is_set()  # no ID to forget yet; closing the socket cancels it
    finally:
        await wire.close()
