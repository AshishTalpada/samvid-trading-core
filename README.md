# Samvid Trading Core

Samvid is a Python trading system for researching strategies and running paper sessions. It collects quotes and candles, evaluates trade proposals, checks risk limits, and reconciles positions with the broker. The backend supports Interactive Brokers and an optional MetaTrader 5 connection.

[Architecture](ARCHITECTURE.md) · [Operations](docs/ops_guide.md) · [Contributing](CONTRIBUTING.md) · [License](LICENSE)

## Run a paper session

Use Python 3.11 and run commands from the repository root. For a fresh checkout, install the locked dependencies with [uv](https://docs.astral.sh/uv/).

```powershell
uv sync --locked
$env:TRADING_MODE = "paper"
uv run python src/main.py
```

If you already use a configured Windows virtual environment named `venv`, start the backend with its interpreter.

```powershell
.\venv\Scripts\python.exe src\main.py
```

Check the startup log for the effective mode. A saved operating-system keyring value takes precedence over the environment. See [.env.example](.env.example) for configuration names. Keep credentials and account details out of Git.

| Mode | Behavior |
| --- | --- |
| `paper` | Runs locally without attaching to a broker. |
| `ibkr_paper` | Connects to a paper account through TWS or IB Gateway. Verify the account and configured socket port before use. |
| `live` | Can send orders to a funded account. Requires explicit confirmation at startup. |

## Follow a decision

1. The data pipeline stores candles and publishes updates. The scanner checks the US equity session and data freshness.
2. Pattern detectors produce candidate entries, stops, and targets. The coordinator collects votes and checks sizing and execution constraints.
3. Approved proposals can reach the broker. The position monitor handles exits and reconciliation compares local records with broker positions.
4. The learning engine validates exit records before including them in historical statistics.

The [operations guide](docs/ops_guide.md) explains how to distinguish a scheduled pause, a broker connection problem, and an order awaiting confirmation.

See the [event routing map](docs/event-routing.md) for publishers, listeners and delivery checks.

## Check a change

```powershell
uv run python -m pytest tests/ -q --tb=short
uv run ruff check src/ scripts/ tests/
```

Tests exercise components and simulated scenarios. Broker connectivity, fills, and trading results require separate evidence from the relevant session.

## Repository map

| Path | Contents |
| --- | --- |
| [src](src/) | Backend, broker adapters, market calendar and native extensions |
| [tests](tests/) | Regression tests, simulations and reports |
| [scripts](scripts/) | Startup checks, maintenance and offline analysis |
| [migrations](migrations/) | SQLite schema changes and rollback scripts |
| [frontend](frontend/) | React dashboard |
| [deploy](deploy/) | Monitoring configuration |

SQLite holds the operating ledger in `data/trading.db`. QuestDB can supply time-series data. Runtime files, logs and local settings stay outside version control.
