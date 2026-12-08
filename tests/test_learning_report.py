import sqlite3
from contextlib import closing

import pytest
from generate_trading_report import generate_report, report_candidates


def test_candidate_links_require_uniqueness_on_both_sides(capsys):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE agent_d_trades(symbol, pattern, outcome, pnl);
            CREATE TABLE trades(instrument, pattern, outcome, pnl_dollars, net_pnl);
            INSERT INTO agent_d_trades VALUES
                ('A','p','WIN',10), ('B','p','WIN',10), ('B','p','WIN',10),
                ('C','p','WIN',10), ('D','p','LOSS',0);
            INSERT INTO trades VALUES
                ('A','p','WIN',11,10), ('B','p','WIN',11,10),
                ('C','p','WIN',11,10), ('C','p','WIN',11,10);
        """)
        db.execute("PRAGMA query_only=ON")
        report_candidates(db)
    output = capsys.readouterr().out
    assert "net_pnl: unique=1, ambiguous=3, unmatched=0" in output
    assert "pnl_dollars: unique=0, ambiguous=0, unmatched=4" in output


def test_report_excludes_invalid_values(tmp_path, capsys):
    path = tmp_path / "history.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TABLE agent_d_trades(symbol, pattern, pnl, r_multiple, regime, recorded_at, outcome, trade_id)"
        )
        db.executemany(
            "INSERT INTO agent_d_trades(pnl) VALUES (?)", [(10,), (0,), (None,), ("bad",)]
        )
        db.execute("UPDATE agent_d_trades SET outcome='LOSS', trade_id=' UNKNOWN ' WHERE pnl=0")
        db.commit()
    generate_report(str(path))
    output = " ".join(capsys.readouterr().out.split())
    assert "Excluded missing or invalid P&L: 2" in output
    assert "Aggregates unavailable" in output
    assert "Total P&L" not in output
    assert "Outcome/P&L conflicts: 1" in output
    assert "Missing or placeholder trade IDs: 4 of 4" in output
    assert "Excluded rows (counted once): 4 of 4" in output


def test_report_filters_ambiguous_ids_before_invalid_siblings(tmp_path, capsys):
    path = tmp_path / "history.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TABLE agent_d_trades(symbol, pattern, pnl, r_multiple, regime, recorded_at, outcome, trade_id)"
        )
        db.executemany(
            "INSERT INTO agent_d_trades(trade_id, outcome, pnl) VALUES (?, ?, ?)",
            [
                ("a", " win ", 10),
                ("b", "LOSS", -3),
                ("c", "WIN", 999),
                (" c ", "LOSS", None),
                ("d", "loss", 20),
                ("e", "OPEN", 50),
            ],
        )
        db.commit()
    generate_report(str(path))
    output = " ".join(capsys.readouterr().out.split())
    assert "Rows sharing a trade ID: 2" in output
    assert "Excluded rows (counted once): 4 of 6" in output
    assert "Positive P&L share: 50.00%" in output
    assert "Total P&L: $7.00" in output
    assert "Avg R-Multiple: N/A" in output


def test_report_never_creates_missing_database(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(sqlite3.OperationalError):
        generate_report(str(path))
    assert not path.exists()
