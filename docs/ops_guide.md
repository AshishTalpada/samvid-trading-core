# Operating a paper session

Run commands from the project root with the same interpreter used to start the backend. The examples use the Windows `venv` environment.

## Inspect startup

```powershell
Get-Content logs\trading_system.log -Tail 40
Get-Content logs\watchdog.log -Tail 5
```

Check the timestamp, effective trading mode and active broker. Use the current session's messages when investigating an alert. Redact account identifiers and credentials before sharing logs.

| Observation | What to check |
| --- | --- |
| Market data paused | Check Eastern time against the [exchange calendar](https://www.nyse.com/trade/hours-calendars), including early closes. |
| Connection refused | Match the configured host and port to the paper session in TWS or Gateway. Check [socket settings](https://www.interactivebrokers.com/docs/tws-api/doc/api-settings). |
| Read-only connection | Account data may be available while order access is restricted. Check the intended permissions before reconnecting. |
| Learning history excluded | Check exit identifiers, timestamps and outcome consistency. Retain original rows for investigation. |
| Position mismatch | Compare the broker's positions, open orders and recent fills with the local ledger before resuming entries. |

## Inspect the API

Use the configured API port and authentication settings. The default port is `8000`. Check `/health` for component status, `/state` for the current snapshot and `/ledger` for decisions. A response from the API alone does not confirm a fill.

## Stop the backend

```powershell
.\venv\Scripts\python.exe scripts\request_shutdown.py --timeout 60
```

The shutdown helper validates the recorded process ID. Confirm the process has stopped before launching another instance. Check orders and positions directly with the broker after shutdown.
