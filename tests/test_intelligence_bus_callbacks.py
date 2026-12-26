import asyncio

import pytest

from src.intelligence_bus import SharedIntelligenceBus


class Recorder:
    def __init__(self) -> None:
        self.payloads: list[dict] = []
        self.called = asyncio.Event()

    async def handle(self, payload: dict) -> None:
        self.payloads.append(payload)
        self.called.set()


@pytest.mark.asyncio
async def test_bound_callback_registration_is_idempotent_and_removable() -> None:
    bus = SharedIntelligenceBus()
    recorder = Recorder()
    bus.on("test.event", recorder.handle)
    bus.on("test.event", recorder.handle)

    await bus.publish("test.event", {"value": 1})
    await asyncio.wait_for(recorder.called.wait(), timeout=1.0)
    assert recorder.payloads == [{"value": 1}]

    recorder.called.clear()
    bus.off("test.event", recorder.handle)
    await bus.publish("test.event", {"value": 2})
    await asyncio.sleep(0.05)

    assert recorder.payloads == [{"value": 1}]
    assert bus._callback_workers == {}


@pytest.mark.asyncio
async def test_callback_exception_balances_worker_queue() -> None:
    bus = SharedIntelligenceBus()

    async def failing_handler(payload: dict) -> None:
        raise RuntimeError(str(payload))

    bus.on("test.error", failing_handler)
    worker_queue, _ = bus._callback_workers[bus._handler_key(failing_handler)]

    await bus.publish("test.error", {"value": 1})
    await asyncio.sleep(0.05)
    await asyncio.wait_for(worker_queue.join(), timeout=1.0)

    bus.off("test.error", failing_handler)


@pytest.mark.asyncio
async def test_burst_fanout_with_slow_consumer_and_read_only_activity():
    bus = SharedIntelligenceBus()
    slow = bus.subscribe("tick.batch", maxsize=1)
    fast = bus.subscribe("tick.batch")
    unrelated = bus.subscribe("trade.entry")
    activity = bus.subscribe_activity()
    stalled = bus.subscribe_activity(maxsize=1)
    seen = []

    def record(payload):
        seen.append(payload)
        return {"ok": True}

    bus.on("tick.batch", record)
    try:
        await asyncio.gather(*(bus.publish("tick.batch", i) for i in range(90)))
        await asyncio.wait_for(bus._callback_workers[record][0].join(), timeout=2)
        assert seen == list(range(90))
        assert fast.qsize() == 90
        assert [await fast.get() for _ in range(90)] == seen
        assert slow.qsize() == stalled.qsize() == 1
        assert unrelated.empty()
        assert activity.qsize() == 90
        assert await activity.get() == {
            "topic": "tick.batch", "sequence": 1, "enqueued": 3, "dropped": 0
        }
        assert (await activity.get())["dropped"] == 1
        assert bus.get_stats()["delivery_drops"] == 89
        assert bus.get_stats()["observer_drops"] == 89
        assert bus.get_stats()["handler_errors"] == 0
    finally:
        await bus.stop()


@pytest.mark.asyncio
async def test_market_snapshot_reaches_agent_b_without_mutating_source():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from agent_b import AgentB
    from brain_data import DataProvider

    bus = SharedIntelligenceBus()
    provider = DataProvider()
    provider.bus = bus
    provider._safe_publish = bus.publish
    provider._get_vix = AsyncMock(return_value=16)
    provider.last_tick_prices = {"XYZ": 12}
    classifier = Mock()
    classifier.classify.return_value = SimpleNamespace(name="test", effective_modifier=1)
    agent = AgentB(bus=bus, classifier=classifier)
    try:
        snapshot = await provider._fetch_market_snapshot("XYZ")
        worker = bus._callback_workers[bus._handler_key(agent.on_market_snapshot)][0]
        await asyncio.wait_for(worker.join(), 1)
        classifier.classify.assert_called_once_with(snapshot)
        assert classifier.classify.call_args.args[0] is not snapshot
        assert bus.get_stats()["handler_errors"] == 0
    finally:
        await bus.stop()
