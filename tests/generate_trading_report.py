import sqlite3
from contextlib import closing
from pathlib import Path

import pandas as pd


def report_candidates(conn: sqlite3.Connection) -> None:
    """Count possible links, never infer identity or rewrite historical records."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(trades)")}
    if not {"instrument", "pattern", "outcome", "pnl_dollars", "net_pnl"} <= columns:
        print("Local ledger comparison unavailable: missing table or columns.")
        return
    print("Candidate links only (same symbol, pattern, outcome and cents; not proof of identity)")
    for amount in ("pnl_dollars", "net_pnl"):
        # Group both sides first so repeated learning rows cannot claim a unique match.
        unique, ambiguous, unmatched = conn.execute(
            f"""
            WITH learning AS (
                SELECT upper(trim(symbol)) AS ticker, trim(pattern) AS strategy,
                       upper(trim(outcome)) AS label, round(pnl, 2) AS value, count(*) AS n
                FROM agent_d_trades
                WHERE typeof(pnl) IN ('integer','real') AND abs(pnl) < 1e308
                  AND trim(symbol) <> '' AND upper(trim(pattern)) NOT IN ('','UNKNOWN')
                  AND ((upper(trim(outcome))='WIN' AND round(pnl,2)>0)
                    OR (upper(trim(outcome))='LOSS' AND round(pnl,2)<0))
                GROUP BY 1,2,3,4
            ), ledger AS (
                SELECT upper(trim(instrument)) AS ticker, trim(pattern) AS strategy,
                       upper(trim(outcome)) AS label, round({amount},2) AS value, count(*) AS m
                FROM trades WHERE typeof({amount}) IN ('integer','real')
                GROUP BY 1,2,3,4
            )
            SELECT total(CASE WHEN n=1 AND m=1 THEN n END),
                   total(CASE WHEN m IS NOT NULL AND (n>1 OR m>1) THEN n END),
                   total(CASE WHEN m IS NULL THEN n END)
            FROM learning LEFT JOIN ledger USING(ticker,strategy,label,value)
            """
        ).fetchone()
        print(
            f"{amount}: unique={int(unique)}, ambiguous={int(ambiguous)}, unmatched={int(unmatched)}"
        )


def generate_report(db_path: str = "data/trading.db") -> None:

    # Query performance
    query = """
    SELECT
        symbol,
        pattern,
        outcome,
        trade_id,
        pnl,
        r_multiple,
        regime,
        recorded_at
    FROM agent_d_trades
    """
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute("BEGIN")
        df = pd.read_sql_query(query, conn)
        report_candidates(conn)

    if df.empty:
        print("No trades found in database.")
        return

    print("Source: agent_d_trades (learning records, not reconciled broker fills)")
    ids = df["trade_id"].fillna("").astype(str).str.strip()
    usable = ids[~ids.str.upper().isin(["", "UNKNOWN", "NONE", "NULL", "N/A"])]
    # Check before filtering: even an invalid sibling makes the ID ambiguous.
    unique_ids = usable[~usable.duplicated(keep=False)]
    print(f"Missing or placeholder trade IDs: {len(df) - len(usable)} of {len(df)}")
    print(f"Distinct non-placeholder trade IDs: {usable.nunique()}")
    print(f"Rows sharing a trade ID: {len(usable) - len(unique_ids)}")
    dates = df["recorded_at"].dropna()
    if not dates.empty:
        print(f"Recorded: {dates.min()} to {dates.max()}")
    for column in ("pnl", "r_multiple"):
        df[column] = pd.to_numeric(df[column], errors="coerce").replace(
            [float("inf"), float("-inf")], float("nan")
        )
    print(f"Excluded missing or invalid P&L: {df['pnl'].isna().sum()}")
    outcome = df["outcome"].fillna("").astype(str).str.strip().str.upper()
    known = outcome.isin(["WIN", "LOSS"])
    consistent = ((outcome == "LOSS") & (df.pnl < 0)) | ((outcome == "WIN") & (df.pnl > 0))
    conflicts = known & df.pnl.notna() & ~consistent
    eligible = df.index.isin(unique_ids.index) & consistent
    print(f"Non-WIN/LOSS labels: {(~known).sum()}")
    print(f"Outcome/P&L conflicts: {conflicts.sum()}")
    print(f"Zero P&L records: {(df.pnl == 0).sum()}")
    print(f"Excluded rows (counted once): {(~eligible).sum()} of {len(df)}")
    df = df.loc[eligible]
    if df.empty:
        print("No unique, internally consistent WIN/LOSS records. Aggregates unavailable.")
        return
    total_trades = len(df)
    winning_trades = len(df[df["pnl"] > 0])
    win_rate = winning_trades / total_trades * 100
    total_pnl = df["pnl"].sum()
    avg_pnl = df["pnl"].mean()
    avg_r = df["r_multiple"].mean()
    max_win = df.loc[df.pnl > 0, "pnl"].max()
    max_loss = df.loc[df.pnl < 0, "pnl"].min()

    print("\n" + "=" * 50)
    print("FILTERED WIN/LOSS SUBSET ONLY (NOT BROKER VERIFIED)")
    print("=" * 50)
    print(f"Usable records:    {total_trades:,}")
    print(f"Positive P&L share: {win_rate:.2f}%")
    print(f"Total P&L:         ${total_pnl:,.2f}")
    print(f"Avg P&L per Trade: ${avg_pnl:,.2f}")
    print("Avg R-Multiple:   ", f"{avg_r:.2f}R" if pd.notna(avg_r) else "N/A")
    print("-" * 50)
    print("Largest Win:      ", f"${max_win:,.2f}" if pd.notna(max_win) else "N/A")
    print("Largest Loss:     ", f"${max_loss:,.2f}" if pd.notna(max_loss) else "N/A")
    print("=" * 50)

    # Pattern Analysis
    print("\nPatterns by record count:")
    pattern_stats = df.groupby("pattern", dropna=False).agg(
        {"pnl": ["count", "sum", "mean"], "r_multiple": "mean"}
    )
    pattern_stats.columns = ["Count", "Total P&L", "Avg P&L", "Avg R"]
    print(pattern_stats.sort_values(by="Count", ascending=False).to_string())
    print("=" * 50 + "\n")


if __name__ == "__main__":
    generate_report()
