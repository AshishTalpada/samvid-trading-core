# How a trading session works

[TradingSystem](src/main.py) starts the process, checks the singleton lock, opens the database and initializes the configured broker connections. It supervises the data pipeline, health monitors and [TradingBrain](src/brain.py).

## From a quote to an order

| Stage | Responsibility | Code |
| --- | --- | --- |
| Ingestion | Collect quotes, bars, news and market context. Publish updates and store candles. | [Pipeline](src/data_pipeline.py), [event bus](src/intelligence_bus.py) |
| Discovery | Check session hours and freshness, classify the regime and look for price patterns. | [Calendar](src/market_calendar.py), [data access](src/brain_data.py), [patterns](src/agent_a.py) |
| Decision | Assemble a proposal, evaluate risk and votes, and record why it passed or failed. | [Coordinator](src/coordinator.py), [decision engine](src/sovereign_decision_engine.py) |
| Execution | Submit the selected order through the active adapter and record broker responses. | [Execution](src/brain_execution.py), [IBKR](src/agent_c_ibkr.py), [MT5](src/agent_c_mt5.py) |
| Exit | Evaluate stops and targets, process fills and update the ledger. | [Monitor](src/brain_position.py), [exit rules](src/exit_intelligence.py) |

The scanner state and order permissions answer different questions. [Brain state](src/brain_fsm.py) identifies the current processing stage. [Trading state](src/trading_state.py) controls whether orders can be submitted. A scanner can remain in its scanning state while the exchange is closed.

## Storage and recovery

[Market data access](src/brain_data.py) checks cached bars and can read QuestDB or SQLite. A missing bar and a stale bar have different handling. [Reconciliation](src/brain_reconcile.py) compares the ledger with broker positions after a restart or reconnect. Treat an unavailable broker snapshot as unknown exposure.

[Agent D](src/agent_d.py) consumes exit events and market observations. When investigating a discrepancy, compare accepted records with source rows and check identifiers, timestamps, outcome labels and numeric values before rebuilding summaries.

## Monitoring

The [API](src/api_server.py) exposes health and state snapshots, decision history and a WebSocket stream. The [watchdog](src/watchdog.py) monitors the heartbeat separately. A heartbeat confirms process activity. To evaluate execution readiness, check the broker, permissions, session and data freshness together.
