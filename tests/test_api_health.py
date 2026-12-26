import json
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from api_server import APIServer


def _server_with_snapshot(overall: str) -> APIServer:
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE system_state (key TEXT PRIMARY KEY, value TEXT, updated_at TIMESTAMP)"
    )
    db.execute(
        "INSERT INTO system_state (key, value, updated_at) VALUES (?, ?, ?)",
        (
            "service_health",
            json.dumps({"overall": overall, "readiness": "DEGRADED_READY"}),
            "2026-05-31 06:30:00",
        ),
    )
    db.commit()

    brain = SimpleNamespace(
        contrarian_agent=object(),
        chaos_agent=object(),
        contagion_sentinel=object(),
        audit_agent=object(),
    )
    server = APIServer.__new__(APIServer)
    server.system = SimpleNamespace(
        bus=object(),
        db_conn=db,
        trading_brain=brain,
    )
    return server


def test_api_health_payload_includes_authoritative_degraded_snapshot() -> None:
    server = _server_with_snapshot("DEGRADED")

    payload = server._build_health_payload()

    assert payload["status"] == "DEGRADED"
    assert payload["production"]["overall"] == "DEGRADED"
    assert payload["production"]["updated_at"] == "2026-05-31 06:30:00"
    assert payload["components"]["advisory_agents"] == {
        "contrarian_agent": "UP",
        "chaos_agent": "UP",
        "contagion_sentinel": "UP",
        "audit_agent": "UP",
    }


def test_api_health_payload_marks_production_offline_as_down() -> None:
    server = _server_with_snapshot("OFFLINE")

    payload = server._build_health_payload()

    assert payload["status"] == "DOWN"
    assert payload["production"]["overall"] == "OFFLINE"


def test_api_liveness_probe_does_not_require_operator_credentials() -> None:
    system = SimpleNamespace(
        bus=SimpleNamespace(
            on=lambda *_args: None,
            subscribe=lambda *_args, **_kwargs: None,
        )
    )
    server = APIServer(system)

    response = TestClient(server.app).get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "UP"}


def test_api_state_collection_latency_is_measured(monkeypatch) -> None:
    monkeypatch.setattr("api_server.time.perf_counter", lambda: 10.012345)
    health: dict = {}

    APIServer._annotate_collection_latency(health, 10.0)

    assert health["latency_ms"] == pytest.approx(12.345)
    assert health["latency_source"] == "api_state_collection"


def test_operator_order_health_excludes_broker_terminal_statuses() -> None:
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE persistent_orders (orderId INTEGER PRIMARY KEY, status TEXT)")
    db.executemany(
        "INSERT INTO persistent_orders (orderId, status) VALUES (?, ?)",
        [
            (1, "Filled"),
            (2, "Cancelled"),
            (3, "Inactive"),
            (4, "ApiCancelled"),
            (5, "Submitted"),
            (6, "ReconciliationRequired"),
        ],
    )
    truth = {
        "order_health": {
            "persistent_orders": 0,
            "stale_orders": 0,
            "reconciliation_required": 0,
        }
    }

    APIServer._populate_order_health(db.cursor(), truth)

    assert truth["order_health"] == {
        "persistent_orders": 6,
        "stale_orders": 1,
        "reconciliation_required": 1,
    }


def test_operator_component_probes_contain_optional_client_failures() -> None:
    class BrokenIBKR:
        def isConnected(self) -> bool:
            raise RuntimeError("socket closed")

    class BrokenMT5:
        def terminal_info(self):
            raise RuntimeError("terminal unavailable")

    server = APIServer.__new__(APIServer)
    server.system = SimpleNamespace(
        ibkr_client=BrokenIBKR(),
        mt5_client=BrokenMT5(),
        questdb=SimpleNamespace(is_active=True),
        dhatu_oracle=object(),
        trading_brain=SimpleNamespace(is_running=True),
    )

    statuses = server._operator_component_statuses()

    assert statuses == {
        "ibkr": "ERROR",
        "mt5": "ERROR",
        "qdb": "ONLINE",
        "dhatu": "ONLINE",
        "brain": "ONLINE",
        "sovereign": "ONLINE",
    }


@pytest.mark.asyncio
async def test_health_exposes_bus_counters_and_only_alert_metadata():
    import asyncio

    from intelligence_bus import SharedIntelligenceBus

    server = _server_with_snapshot("ONLINE")
    bus = server.system.bus = SharedIntelligenceBus()
    server._subscribe_to_bus()
    try:
        await bus.publish("system.alert", {
            "source": "AgentC_IBKR", "type": "BROKER_DISCONNECTED", "message": "private"
        })
        worker = bus._callback_workers[bus._handler_key(server._record_system_alert)][0]
        await asyncio.wait_for(worker.join(), 1)
        health = server._build_health_payload()
        assert health["status"] == "UP"
        components = health["components"]
        assert components["event_bus"]["callbacks"]["system.alert"] == 1
        assert components["last_system_alert"]["type"] == "BROKER_DISCONNECTED"
        assert "private" not in json.dumps(health)
    finally:
        await bus.stop()
        server.system.db_conn.close()


@pytest.mark.asyncio
async def test_learning_health_tracks_bus_ingestion_and_restart(tmp_path, monkeypatch):
    import asyncio

    from agent_d import LiveLearningEngine
    from intelligence_bus import SharedIntelligenceBus

    monkeypatch.chdir(tmp_path)
    path = str(tmp_path / "test.db")
    server = _server_with_snapshot("ONLINE")
    bus = server.system.bus = SharedIntelligenceBus()
    brain = server.system.trading_brain
    learner = brain.live_learner = LiveLearningEngine(db_path=path, bus=bus)
    updates = bus.subscribe("calibration.update")
    worker = brain._learner_task = asyncio.create_task(learner.run())
    try:
        await asyncio.sleep(0)
        await bus.publish("trade.exit", {
            "trade_id": "test", "symbol": "XYZ", "pattern": "flag",
            "pnl": 5, "r_multiple": 2, "exit_type": "BROKER_PROTECTIVE_FILL",
            "exit_recorded_at": "2026-06-22T15:00:00+00:00",
        })
        update = await asyncio.wait_for(updates.get(), 3)
        status = server._build_health_payload()["components"]["learning"]
        assert status["worker_running"] and status["history_loaded"]
        assert status["accepted"] == update["n_trades"] == 1
        assert status["wins"] == 1 and not status["matrix_active"]
        assert LiveLearningEngine(db_path=path).learning_status()["accepted"] == 1
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await bus.stop()
        server.system.db_conn.close()
