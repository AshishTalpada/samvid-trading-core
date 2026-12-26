# Event routing

The main process passes a shared bus to the trading components. Each publication goes to the queues and callbacks registered for its topic. An order has one execution path through the coordinator. A registered position produces `trade.entry`. Reconcile the broker record separately to confirm fills.

## How to check delivery

- On authenticated `/health`, inspect `components.event_bus` for queue and callback registrations, total publications, missed deliveries and handler errors. Counters reset on restart. `components.last_system_alert` records the latest alert type, source and receipt time when available. Check current broker health separately.
- From an in-process diagnostic task, retain the queue returned by `bus.subscribe_activity()` and read it with `await queue.get()`. Each record contains a topic, sequence, number of enqueues and missed deliveries. It contains no order payload. A full diagnostic queue increments `observer_drops`.
- A successful enqueue confirms delivery to a queue. A listener can still fail during processing. Compare `handler_errors` with the logs. Queue readers manage their own errors. The bus has no persistent replay.
- An event can have no local listener. Check whether its optional module is active before treating this as a fault. The separate `process_manager` prototype uses IPC and has no active order publisher. Keep it disconnected from the coordinator.

## Source map

This inventory covers literal topic names in Python publish and registration calls under `src/`. It includes optional modules, benchmarks and diagnostics. Dynamic routes, external clients and direct function calls are outside this inventory.

| Topic | Publishers | Listeners |
| --- | --- | --- |
| `alpha.decay` | `agent_d` | — |
| `apex.telemetry` | `resilience_layer` | `api_server` |
| `brain.warmup` | `brain` | — |
| `calibration.update` | `agent_d` | `api_server`, `brain` |
| `candle.batch` | `data_pipeline`, `tv_quote_streamer` | `api_server`, `brain` |
| `command.remote` | `telegram_remote` | `brain` |
| `consensus.update` | `coordinator`, `sovereign_decision_engine` | `api_server` |
| `evolution.knowledge_shift` | `knowledge_ingestor` | — |
| `exit.skipped` | `brain_position` | — |
| `institutional.flow` | `data_pipeline` | `brain`, `dhatu_oracle` |
| `macro.impact` | `data_pipeline` | `brain`, `dhatu_oracle` |
| `market.observation` | `brain`, `tv_quote_streamer` | `agent_d` |
| `market.snapshot` | `brain_data` | `agent_b` |
| `mind.dialogue` | `main`, `mind_bridge` | `api_server` |
| `news.event` | `data_pipeline` | `brain`, `dhatu_oracle` |
| `news.hft` | `dhatu_oracle` | `api_server`, `brain`, `dhatu_oracle` |
| `news.update` | `data_pipeline` | `mind_observer` |
| `notification.telegram` | `brain`, `brain_reconcile` | `telegram_remote` |
| `observation.learning` | `agent_d` | — |
| `oracle.freeze` | `dhatu_oracle` | `brain` |
| `oracle.state` | `dhatu_oracle` | `api_server`, `brain`, `telegram_remote` |
| `research.digest` | `data_pipeline` | — |
| `signal.execute` | — | `process_manager` |
| `system.alert` | `agent_c_ibkr`, `ibkr_streamer` | `api_server` |
| `system.health` | `main` | `api_server` |
| `system.pulse` | `brain` | `api_server` |
| `system.state` | `brain` | `api_server` |
| `system.status` | `main` | `mind_ghost` |
| `tick.batch` | `tick_batcher` | `backend_reliability_probe`, `performance_bench`, `questdb_candle_writer` |
| `tick.hft` | `ibkr_streamer`, `tv_quote_streamer` | `api_server`, `brain`, `main` |
| `trade.entry` | `coordinator` | `telegram_remote` |
| `trade.exit` | `brain_position` | `adaptive_learning`, `agent_d`, `neural_governance`, `telegram_remote` |
