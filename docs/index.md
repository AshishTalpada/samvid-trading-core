# Samvid Trading Core

Samvid records how a candidate trade moves from market data through risk checks, broker submission and position reconciliation. Use the session log and decision ledger to investigate why a proposal was accepted, deferred or rejected.

## Start here

- [Install and run a paper session](https://github.com/AshishTalpada/samvid-trading-core#run-a-paper-session)
- [Check a running session](ops_guide.md)
- [Trace a trade through the backend](https://github.com/AshishTalpada/samvid-trading-core/blob/main/ARCHITECTURE.md)

## Reading a session

A connected broker can still restrict order access. A healthy scanner can pause outside exchange hours. Check the reason attached to each component before changing broker settings or restarting the process.
