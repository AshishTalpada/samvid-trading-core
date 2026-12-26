"""
Tests for DataPipeline DB and Polars consistency.
"""

import os
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest


@pytest.fixture
def pipeline_with_db():
    """Create a DataPipeline with a temporary SQLite DB."""
    import sys

    src = os.path.join(os.path.dirname(__file__), "..", "src")
    if src not in sys.path:
        sys.path.insert(0, src)

    from data_pipeline import DataPipeline

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        pipeline = DataPipeline(db_path=db_path)
        yield pipeline


@pytest.mark.asyncio
async def test_yahoo_outage_preserves_other_news_and_retries(pipeline_with_db, monkeypatch):
    import data_pipeline

    pipeline = pipeline_with_db
    pipeline.finnhub_key = ""
    from intelligence_bus import SharedIntelligenceBus
    pipeline.bus = SharedIntelligenceBus()
    summaries = pipeline.bus.subscribe("news.update")
    articles = pipeline.bus.subscribe("news.event")
    calls = []

    async def other_news(symbol, limit):
        return [{"headline": f"Update for {symbol}", "source": "Other"}]

    def ticker(symbol):
        calls.append(symbol)
        if len(calls) == 1:
            raise RuntimeError("*** YAHOO! FINANCE IS CURRENTLY DOWN! ***")
        return SimpleNamespace(news=[{"title": "Recovery"}])

    pipeline.openbb = SimpleNamespace(is_available=True, fetch_news=other_news)
    monkeypatch.setattr(data_pipeline.yf, "Ticker", ticker)
    await pipeline.fetch_news("SPY")
    assert summaries.qsize() == articles.qsize() == 1
    article = await articles.get()
    assert await summaries.get() == {
        "symbol": "SPY", "headlines": ["Update for SPY"], "avg_sentiment": article["sentiment"]
    }
    assert (await pipeline.fetch_news("QQQ"))[0]["headline"] == "Update for QQQ"
    assert summaries.empty()
    assert calls == ["SPY"]
    pipeline._yahoo_news_retry_at = time.monotonic() - 1
    assert (await pipeline.fetch_news("DIA"))[-1]["headline"] == "Recovery"
    assert calls == ["SPY", "DIA"]


def test_init_database_creates_tables(pipeline_with_db) -> None:
    """_init_database should create the ohlcv table."""
    conn = sqlite3.connect(pipeline_with_db.db_path)
    try:
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='ohlcv'"
        )
        assert cursor.fetchone() is not None
    finally:
        conn.close()


def test_get_last_timestamp_no_data(pipeline_with_db) -> None:
    """get_last_timestamp should return None when no data exists."""
    result = pipeline_with_db.get_last_timestamp("SPY")
    assert result is None


def test_get_last_timestamp_with_data(pipeline_with_db) -> None:
    """get_last_timestamp should parse the most recent timestamp."""
    now = datetime.now(timezone.utc)
    conn = sqlite3.connect(pipeline_with_db.db_path)
    try:
        conn.execute(
            "INSERT INTO ohlcv (symbol, timeframe, timestamp, open, high, low, close, volume) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("SPY", "1m", now.isoformat(), 100.0, 101.0, 99.0, 100.5, 1000),
        )
        conn.commit()
    finally:
        conn.close()

    result = pipeline_with_db.get_last_timestamp("SPY")
    assert result is not None


def test_safe_polars_from_pandas_conversion() -> None:
    """safe_polars_from_pandas should convert a pandas DataFrame to Polars."""
    import pandas as pd
    import polars as pl

    from pandas_safety import safe_polars_from_pandas

    pdf = pd.DataFrame({"Open": [1.0], "High": [2.0], "Close": [1.5]})
    pl_df = safe_polars_from_pandas(pdf)
    assert isinstance(pl_df, pl.DataFrame)
    assert len(pl_df) == 1
    assert set(pl_df.columns) == {"Open", "High", "Close"}


@pytest.mark.asyncio
async def test_realtime_tick_outranks_polling_fallback(pipeline_with_db, monkeypatch) -> None:
    monkeypatch.setattr(
        "data_pipeline.yf.Ticker",
        lambda _symbol: SimpleNamespace(fast_info={"lastPrice": 400.0}),
    )
    pipeline_with_db.qdb = SimpleNamespace(enabled=False)
    pipeline_with_db.finnhub_key = ""
    pipeline_with_db.openbb = None
    pipeline_with_db.record_realtime_tick(
        {"symbol": "SPY", "price": 525.25, "source": "TradingView_WS"}
    )

    price = await pipeline_with_db.get_current_price("SPY")

    assert price == pytest.approx(525.25)
    assert pipeline_with_db._price_cache_source["SPY"] == "TradingView_WS"


@pytest.mark.asyncio
async def test_stale_realtime_tick_falls_back_to_yfinance(pipeline_with_db, monkeypatch) -> None:
    monkeypatch.setenv("SOVEREIGN_REALTIME_TICK_MAX_AGE_SEC", "1")
    monkeypatch.setattr(
        "data_pipeline.yf.Ticker",
        lambda _symbol: SimpleNamespace(fast_info={"lastPrice": 400.0}),
    )
    pipeline_with_db.qdb = SimpleNamespace(enabled=False)
    pipeline_with_db.finnhub_key = ""
    pipeline_with_db.openbb = None
    pipeline_with_db.record_realtime_tick(
        {"symbol": "SPY", "price": 525.25, "source": "TradingView_WS"}
    )
    pipeline_with_db._price_cache_ts["SPY"] = time.monotonic() - 5.0

    price = await pipeline_with_db.get_current_price("SPY")

    assert price == pytest.approx(400.0)
    assert pipeline_with_db.get_last_price("SPY") is None
