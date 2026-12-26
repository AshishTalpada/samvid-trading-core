import sqlite3
from contextlib import closing

import pytest

from scripts.recover_learning import recover


def test_recovery_is_reviewed_append_only_and_repeatable(tmp_path):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE trades(id INTEGER PRIMARY KEY, broker, trading_mode, notes,
                instrument, timestamp, direction, shares, entry_price, stop_price,
                exit_price, pattern, regime, session, outcome, pnl_dollars, net_pnl,
                r_multiple, hold_hours);
            CREATE TABLE agent_d_trades(trade_id, symbol, pattern, regime, session,
                outcome, pnl, r_multiple, hold_hours);
            INSERT INTO agent_d_trades VALUES(NULL,'OLD','flag','BULL','RTH','LOSS',0,0,1);
            INSERT INTO trades VALUES(7,'ibkr','ibkr_paper','exit_type=BROKER_PROTECTIVE_FILL',
                'XYZ','2026-06-22T14:00:00+00:00','SHORT',3,10,11,8,'flag','BULL',
                'RTH','WIN',6,5,2,1);
        """)
        assert recover(db, tmp_path) == []
        report = tmp_path / "PM_XYZ_20260622_110000.md"
        report.write_text(
            "# TRADE POST-MORTEM: XYZ\n- **Timestamp**: 20260622_110000\n"
            "- **Pattern**: flag\n- **Regime**: BULL\n"
            "- **Outcome**: BROKER_PROTECTIVE_FILL (PnL: $5.00)\nR-Multiple: 2.00x\n",
            encoding="utf-8",
        )
        assert recover(db, tmp_path) == [7]
        with pytest.raises(ValueError):
            recover(db, tmp_path, [8])
        for column, bad, good in (
            ("shares", 4, 3), ("r_multiple", 1, 2), ("notes", "veto", "exit_type=BROKER_PROTECTIVE_FILL"),
            ("trading_mode", "live", "ibkr_paper"), ("net_pnl", -1, 5),
        ):
            db.execute(f"UPDATE trades SET {column}=?", (bad,))
            db.commit()
            assert recover(db, tmp_path) == []
            db.execute(f"UPDATE trades SET {column}=?", (good,))
            db.commit()
        assert recover(db, tmp_path, [7]) == [7]
        assert recover(db, tmp_path, [7]) == []
        assert [tuple(r) for r in db.execute("SELECT trade_id,symbol,pnl FROM agent_d_trades")] == [
            (None, "OLD", 0), ("ledger:7", "XYZ", 5),
        ]
