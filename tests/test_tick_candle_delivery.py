import asyncio

import pytest

from intelligence_bus import SharedIntelligenceBus
from questdb_adapter import QuestDBAdapter
from questdb_candle_writer import CandleWriter
from tick_batcher import TickBatcher


@pytest.mark.asyncio
async def test_quotes_reach_candle_history_and_managed_writer():
    bus = SharedIntelligenceBus()
    adapter = QuestDBAdapter(enabled=True)
    writer = CandleWriter(adapter, timeframes=["1m"])
    batcher = TickBatcher()
    await writer.start(bus)
    listener = bus.subscribe("tick.batch")
    worker = next(iter(bus._callback_workers.values()))[0]
    try:
        for price in (10, 14, 8, 12):
            batcher.push("XYZ", price, size=2)
        await batcher._flush(bus)
        await asyncio.wait_for(worker.join(), 1)
        assert (await asyncio.wait_for(listener.get(), 1))["price"] == 12
        writer._active["XYZ"]["1m"].ts_open -= 60
        batcher.push("XYZ", 15, size=1)
        await batcher._flush(bus)
        await asyncio.wait_for(worker.join(), 1)
        bar, = writer.get_bars("XYZ", "1m")
        assert (bar.open, bar.high, bar.low, bar.close) == (10, 14, 8, 12)
        assert (bar.tick_count, bar.volume) == (4, 8)
        assert adapter._queue.get_nowait() == bar.to_ilp().rstrip()
        assert adapter._queue.empty()
    finally:
        await bus.stop()


@pytest.mark.asyncio
async def test_cancel_mid_flush_preserves_snapshot_and_new_arrivals():
    started = asyncio.Event()
    release = asyncio.Event()
    delivered = []

    class PausedBus:
        async def publish(self, topic, payload):
            started.set()
            await release.wait()
            delivered.append((payload["symbol"], payload["count"]))

    batcher = TickBatcher(flush_interval_ms=1)
    for symbol in ("A", "B", "B"):
        batcher.push(symbol, 10)
    task = asyncio.create_task(batcher.run(PausedBus()))
    await asyncio.wait_for(started.wait(), 1)
    batcher.push("C", 13)
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert delivered == [("A", 1), ("B", 2), ("C", 1)]
