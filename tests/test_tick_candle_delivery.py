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
