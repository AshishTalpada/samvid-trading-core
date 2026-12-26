import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest

import agent_d
from agent_d import LiveLearningEngine


def test_live_learning_engine_treats_mock_history_as_empty(monkeypatch):
    conn = MagicMock()
    conn.execute.return_value.fetchone.return_value = MagicMock()
    conn.execute.return_value.fetchall.return_value = MagicMock()
    monkeypatch.setattr(agent_d._sqlite3, "connect", MagicMock(return_value=conn))

    engine = LiveLearningEngine(db_path=":memory:")

    assert engine._n_trades == 0
    assert engine._n_wins == 0
    assert list(engine._recent_trades) == []


def test_legacy_identity_migration_preserves_only_unambiguous_history(tmp_path):
    path = str(tmp_path / "legacy.db")
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE agent_d_trades(id INTEGER PRIMARY KEY, trade_id TEXT, "
            "symbol TEXT, outcome TEXT, pnl REAL, r_multiple REAL)"
        )
        db.executemany(
            "INSERT INTO agent_d_trades(trade_id,symbol,outcome,pnl,r_multiple) "
            "VALUES (?, 'ABC', 'WIN', 1, 1)",
            [("valid",), ("dup",), (" dup ",), ("UNKNOWN",)],
        )
        original = db.execute("SELECT * FROM agent_d_trades ORDER BY id").fetchall()
    engine = LiveLearningEngine(db_path=path)
    assert engine._n_trades == 1
    assert engine.persist_batch([dict(trade_id="valid", symbol="ABC", outcome="WIN", pnl=1)]) == 0
    assert LiveLearningEngine(db_path=path)._n_trades == 1
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute(
            "SELECT id,trade_id,symbol,outcome,pnl,r_multiple FROM agent_d_trades ORDER BY id"
        ).fetchall() == original


@pytest.mark.asyncio
async def test_live_learning_engine_updates_alpha_watchdog_on_exit(tmp_path):
    bus = MagicMock()
    bus.publish = AsyncMock()
    engine = LiveLearningEngine(db_path=str(tmp_path / "learning.db"), bus=bus)

    await engine._handle_trade_exit(
        {
            "trade_id": "fixture-1",
            "symbol": "SPY",
            "pattern": "opening_range_breakout",
            "pnl": 25.0,
            "r_multiple": 1.2,
            "regime": "TRENDING",
            "session": "RTH",
        }
    )

    strategy_id = "opening_range_breakout|TRENDING|RTH"
    assert engine._latest_alpha_health[strategy_id]["status"] == "WARMING_UP"
    assert engine._latest_alpha_health[strategy_id]["strategy_id"] == strategy_id


@pytest.mark.asyncio
async def test_exit_integrity_survives_restart(tmp_path):
    path = str(tmp_path / "history.db")
    engine = LiveLearningEngine(db_path=path)
    event = dict(trade_id="fixture", symbol="ABC", pattern="example", pnl=1, r_multiple=1)
    for stamp in ("first", "first", "second"):
        await engine._handle_trade_exit(dict(event, exit_recorded_at=stamp))
    for change in (
        {"pnl": None},
        {"pnl": 0},
        {"pnl": float("nan")},
        {"trade_id": None},
        {"outcome": "LOSS"},
    ):
        await engine._handle_trade_exit(event | change)
    assert engine._n_trades == engine._n_wins == 2
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM learning_invalid_records").fetchone() == (6,)
        db.execute("INSERT INTO agent_d_trades(outcome,pnl) VALUES ('LOSS',0)")
    restored = LiveLearningEngine(db_path=path)
    assert restored._n_trades == restored._n_wins == 2
    assert [row["trade_id"] for row in restored._recent_trades] == ["fixture", "fixture"]


@pytest.mark.asyncio
async def test_failed_write_does_not_advance_memory(tmp_path, monkeypatch):
    engine = LiveLearningEngine(db_path=str(tmp_path / "history.db"))
    monkeypatch.setattr(
        engine, "_connect", MagicMock(side_effect=sqlite3.OperationalError("offline"))
    )
    await engine._handle_trade_exit(
        dict(trade_id="fixture", symbol="ABC", pattern="example", pnl=1)
    )
    assert engine._n_trades == 0
    assert not engine._recent_trades


def test_live_learning_engine_can_hydrate_alpha_health_silently(tmp_path):
    engine = LiveLearningEngine(db_path=str(tmp_path / "learning.db"))
    engine.alpha_watchdog.evaluate = MagicMock(return_value={"status": "RETIRE"})

    health = engine._record_alpha_health(
        {"pattern": "ADOPTED_ORPHAN", "regime": "BULL", "session": "RTH", "pnl": -10.0},
        emit_log=False,
    )

    assert health["strategy_id"] == "ADOPTED_ORPHAN|BULL|RTH"
    engine.alpha_watchdog.evaluate.assert_called_once_with(
        "ADOPTED_ORPHAN|BULL|RTH", emit_log=False
    )


def test_live_learning_engine_migrates_legacy_observation_schema(tmp_path):
    db_path = tmp_path / "learning.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE agent_d_market_observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            observed_at TEXT,
            symbol TEXT NOT NULL,
            event_type TEXT NOT NULL,
            pattern TEXT,
            confidence REAL,
            price REAL,
            regime TEXT,
            dhatu_state TEXT,
            source TEXT
        )
        """
    )
    conn.commit()
    conn.close()

    LiveLearningEngine(db_path=str(db_path))

    conn = sqlite3.connect(db_path)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_d_market_observations)")}
    conn.close()
    assert {
        "forward_status",
        "forward_return_5m",
        "forward_return_15m",
        "forward_return_60m",
        "metadata_json",
    } <= columns


@pytest.mark.asyncio
async def test_live_learning_engine_persists_market_observation(tmp_path):
    engine = LiveLearningEngine(db_path=str(tmp_path / "learning.db"))

    await engine._handle_market_observation(
        {
            "observed_at": "2026-06-05T14:00:00+00:00",
            "symbol": "SPY",
            "event_type": "PATTERN_LOW_CONFIDENCE",
            "pattern": "bull_flag",
            "confidence": 57.5,
            "price": 604.25,
            "regime": "TRENDING",
            "dhatu_state": "STHIRA",
            "source": "brain.scan",
            "metadata": {"reason": "confidence below approval floor"},
        }
    )

    conn = sqlite3.connect(tmp_path / "learning.db")
    row = conn.execute(
        """
        SELECT symbol, event_type, pattern, confidence, price, regime, forward_status
        FROM agent_d_market_observations
        """
    ).fetchone()
    conn.close()

    assert row == (
        "SPY",
        "PATTERN_LOW_CONFIDENCE",
        "bull_flag",
        57.5,
        604.25,
        "TRENDING",
        "PENDING",
    )


@pytest.mark.asyncio
async def test_market_observations_mature_into_bounded_forward_returns(tmp_path):
    bus = MagicMock()
    bus.publish = AsyncMock()
    engine = LiveLearningEngine(db_path=str(tmp_path / "learning.db"), bus=bus)

    observations = [
        ("2026-06-05T14:00:00+00:00", 100.0),
        ("2026-06-05T14:05:00+00:00", 101.0),
        ("2026-06-05T14:15:00+00:00", 103.0),
        ("2026-06-05T15:00:00+00:00", 110.0),
    ]
    for observed_at, price in observations:
        await engine._handle_market_observation(
            {
                "observed_at": observed_at,
                "symbol": "SPY",
                "event_type": "PRICE_DRIFT_UP",
                "pattern": "REALTIME_PRICE_DRIFT",
                "price": price,
                "regime": "TRENDING",
            }
        )

    conn = sqlite3.connect(tmp_path / "learning.db")
    row = conn.execute(
        """
        SELECT forward_status, forward_return_5m, forward_return_15m, forward_return_60m
        FROM agent_d_market_observations
        ORDER BY id ASC LIMIT 1
        """
    ).fetchone()
    conn.close()

    assert row[0] == "RESOLVED"
    assert row[1:] == pytest.approx((1.0, 3.0, 10.0))
    learning_events = [
        call.args[1]
        for call in bus.publish.await_args_list
        if call.args[0] == "observation.learning"
    ]
    assert learning_events[-1]["execution_authority"] is False
    edges = engine.observation_edge_summary(min_samples=1)
    assert edges[0]["event_type"] == "PRICE_DRIFT_UP"
    assert edges[0]["samples"] == 1
    assert edges[0]["avg_return_60m_pct"] == pytest.approx(10.0)
    assert edges[0]["shadow_only"] is True


@pytest.mark.asyncio
async def test_market_observation_expiry_does_not_invent_stale_returns(tmp_path):
    engine = LiveLearningEngine(db_path=str(tmp_path / "learning.db"))

    for observed_at, price in (
        ("2026-06-05T14:00:00+00:00", 100.0),
        ("2026-06-05T15:20:00+00:00", 120.0),
    ):
        await engine._handle_market_observation(
            {
                "observed_at": observed_at,
                "symbol": "SPY",
                "event_type": "PRICE_DRIFT_UP",
                "price": price,
            }
        )

    conn = sqlite3.connect(tmp_path / "learning.db")
    row = conn.execute(
        """
        SELECT forward_status, forward_return_5m, forward_return_15m, forward_return_60m
        FROM agent_d_market_observations
        ORDER BY id ASC LIMIT 1
        """
    ).fetchone()
    conn.close()

    assert row == ("EXPIRED", None, None, None)


@pytest.mark.asyncio
async def test_matrix_warmup_increment_and_restart_agree(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = str(tmp_path / "warmup.db")
    engine = LiveLearningEngine(db_path=path)
    limit = engine._matrix.MIN_TRADES
    base = dict(symbol="XYZ", pattern="flag", regime="CHALA", session="RTH")
    rows = [dict(base, trade_id=str(i), outcome="WIN", pnl=5, r_multiple=1)
            for i in range(limit - 1)]
    assert engine.persist_batch(rows) == limit - 1
    engine = LiveLearningEngine(db_path=path)
    assert not engine._matrix.activated
    for i in (limit, limit + 1):
        await engine._handle_trade_exit(dict(base, trade_id=str(i), pnl=-2, r_multiple=-1))
        assert engine._matrix.n_live_historical == i
    key = "flag|VOLATILE|RTH"
    before = engine._matrix.matrix[key]
    assert before.n_trades == limit + 1
    assert before.wins == limit - 1
    assert (tmp_path / "scratch/priors/dynamic_priors.json").exists()
    restored = LiveLearningEngine(db_path=path)
    after = restored._matrix.matrix[key]
    assert after.n_trades == before.n_trades
    assert after.win_rate == pytest.approx(before.win_rate)
    assert after.avg_r == pytest.approx(before.avg_r)
    assert restored.get_win_rate("flag", "CHALA") == pytest.approx(before.win_rate)


@pytest.mark.asyncio
async def test_nontraining_events_remain_auditable_without_affecting_learning(tmp_path):
    import json

    path = str(tmp_path / "filtered.db")
    engine = LiveLearningEngine(db_path=path)
    for i, flags in enumerate((
        {"is_dirty": True}, {"exit_type": "PARTIAL"},
        {"exit_type": "HEARTBEAT_VETO"}, {"exit_type": "LIQUIDATED"},
    )):
        await engine._handle_trade_exit(
            dict(trade_id=str(i + 1), symbol="XYZ", pattern="flag", pnl=-4, r_multiple=-1,
                 exit_recorded_at="2026-06-22T14:00:00+00:00", **flags)
        )
    assert engine._n_trades == LiveLearningEngine(db_path=path)._n_trades == 0
    with sqlite3.connect(path) as db:
        rows = db.execute("SELECT event_json FROM learning_invalid_records").fetchall()
        assert len(rows) == 4
        assert all(json.loads(row[0])["pattern"] == "flag" for row in rows)
