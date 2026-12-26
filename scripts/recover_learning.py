"""Audit legacy rows and optionally append reviewed IBKR paper ledger exits.

Dry run by default. Specify the exact ledger IDs reviewed before using --apply.
No broker ID or fill timestamp is inferred from the old learning records.
"""

import argparse
import math
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo


def corroborated(row, memory):
    """Require one unmodified protective close, reproducible math and its exit report."""
    symbol, pattern = row["instrument"], row["pattern"]
    if not symbol or not pattern or not row["regime"] or symbol in {"MOCK", "TEST"}:
        return False
    if pattern.upper() in {"UNKNOWN", "STRESS_PATTERN"} or "ADOPTED" in pattern.upper():
        return False
    if not all(isinstance(row[k], (float, int)) and math.isfinite(row[k]) for k in (
        "entry_price", "exit_price", "stop_price", "shares", "hold_hours",
        "net_pnl", "pnl_dollars", "r_multiple",
    )):
        return False
    entry, price, stop = row["entry_price"], row["exit_price"], row["stop_price"]
    side = {"LONG": 1, "SHORT": -1}.get(row["direction"], 0)
    net, gross, multiple = row["net_pnl"], row["pnl_dollars"], row["r_multiple"]
    if min(entry, price, stop, row["shares"]) <= 0 or entry == stop or not side:
        return False
    if net > gross or net * multiple <= 0 or row["hold_hours"] < 0:
        return False
    if row["outcome"] != ("WIN" if net > 0 else "LOSS"):
        return False
    move = (price - entry) * side
    if not math.isclose(move * row["shares"], gross, rel_tol=1e-10, abs_tol=1e-8):
        return False
    if not math.isclose(move / abs(entry - stop), multiple, rel_tol=1e-10):
        return False
    try:
        start = datetime.fromisoformat(row["timestamp"])
        if start.tzinfo is None:
            return False
        finish = start + timedelta(hours=row["hold_hours"])
        stamp = finish.astimezone(ZoneInfo("America/New_York")).strftime("%Y%m%d_%H%M%S")
    except (ValueError, TypeError, OverflowError):
        return False
    report = memory / f"PM_{symbol}_{stamp}.md"
    if report.parent != memory or not report.is_file():
        return False
    lines = report.read_text(encoding="utf-8").splitlines()
    return all(line in lines for line in (
        f"# TRADE POST-MORTEM: {symbol}",
        f"- **Timestamp**: {stamp}",
        f"- **Pattern**: {pattern}",
        f"- **Regime**: {row['regime']}",
        f"- **Outcome**: BROKER_PROTECTIVE_FILL (PnL: ${net:,.2f})",
    )) and any(f"R-Multiple: {multiple:.2f}x" in line for line in lines)


def recover(db, memory, approved=()):
    """Require an exact reviewed set, serialize writers and never edit source rows."""
    db.row_factory = sqlite3.Row
    approved = set(approved)
    with db:
        db.execute("BEGIN IMMEDIATE" if approved else "BEGIN")
        rows = db.execute("""
            SELECT * FROM trades WHERE broker='ibkr' AND trading_mode='ibkr_paper'
            AND notes='exit_type=BROKER_PROTECTIVE_FILL' AND outcome IN ('WIN','LOSS')
            ORDER BY id
        """).fetchall()
        counts = Counter((r["instrument"], r["timestamp"]) for r in rows)
        eligible = {}
        for row in rows:
            if counts[row["instrument"], row["timestamp"]] != 1 or not corroborated(row, memory):
                continue
            identity = f"ledger:{row['id']}"
            if db.execute("""
                SELECT 1 FROM agent_d_trades WHERE trim(trade_id)=?
                OR (symbol=? AND pattern=? AND round(pnl,2)=round(?,2)) LIMIT 1
            """, (identity, row["instrument"], row["pattern"], row["net_pnl"])).fetchone():
                continue
            eligible[row["id"]] = row
        if approved:
            already = {key for key in approved if db.execute(
                "SELECT 1 FROM agent_d_trades WHERE trade_id=?", (f"ledger:{key}",)
            ).fetchone()}
            if approved - already != set(eligible):
                raise ValueError("Reviewed IDs differ from the current audit. Nothing applied.")
            for key, row in eligible.items():
                db.execute("""
                    INSERT INTO agent_d_trades
                    (trade_id,symbol,pattern,regime,session,outcome,pnl,r_multiple,hold_hours)
                    VALUES (?,?,?,?,?,?,?,?,?)
                """, (f"ledger:{key}", row["instrument"], row["pattern"], row["regime"],
                      row["session"] or "UNKNOWN", row["outcome"], row["net_pnl"],
                      row["r_multiple"], row["hold_hours"]))
        return list(eligible)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--memory", type=Path, default=Path("data/memory"))
    parser.add_argument("--apply", type=int, nargs="+", metavar="LEDGER_ID")
    args = parser.parse_args()
    mode = "rw" if args.apply else "ro"
    with closing(sqlite3.connect(args.database.resolve().as_uri() + "?mode=" + mode, uri=True)) as db:
        print("Missing IDs, placeholder IDs, zero losses:", db.execute("""
            SELECT sum(trade_id IS NULL), sum(upper(trim(trade_id))='UNKNOWN'),
                   sum(pnl=0 AND outcome='LOSS') FROM agent_d_trades
        """).fetchone())
        results = recover(db, args.memory, args.apply or ())
        print("Appended" if args.apply else "Eligible", len(results), results)
