# Troubleshooting

For scheduling issues, run `.\binus.ps1 schedule-status` and check the **BINUS Academic Fail-Safe** entries in Task Scheduler. The daily task contains both the account-specific logon trigger and the daily calendar trigger. The deadline task exists while a deadline check, retry or deferral is pending. The Telegram task appears after owner pairing when scheduling is enabled. A logged-out or sleeping laptop catches up once the account is available. Windows may delay a missed time trigger.

For Telegram, inspect `.\binus.ps1 telegram-status`. An unpaired installation needs the local setup prompt. An expired pairing link can be replaced by running setup again. A rotated token for the same bot can be entered there too. Use a dedicated bot because Telegram delivers incoming updates to one consumer. A webhook conflict or another poller can prevent the worker from receiving replies. [Telegram Bot API](https://core.telegram.org/bots/api#getupdates)


After a failed or partial refresh, the worker keeps discovery pending and schedules a retry after 10, 30 or 60 minutes. After the third retry, the next daily discovery or earlier deadline checkpoint provides another attempt. Run a manual sync to see diagnostics immediately. Re-run the registration script after moving the project or changing its schedule. Remove tasks from the old installation before moving the project to a different folder.

| Symptom | Action |
| --- | --- |
| Python launcher unavailable | Pass the full 64-bit Python 3.14 executable path to `scripts/install.ps1 -Python`. On this machine the installation is under `%LOCALAPPDATA%\Python\pythoncore-3.14-64`. |
| PowerShell blocks unsigned local scripts | Under your Windows policy, a session-scoped `Set-ExecutionPolicy -Scope Process RemoteSigned` can allow locally created scripts. An administrator-managed policy takes precedence. |
| Edge could not start | Confirm Microsoft Edge is installed for this Windows account. Close only a leftover window using the dedicated project profile. Retry `auth`. |
| Login challenge or `login_required` | Run `auth` and complete Microsoft's current sign-in process. Do not paste a password, recovery code or MFA code into chat or PowerShell. |
| `access_denied` | Check the page manually for an account or university permission issue. A forbidden page is distinct from expired credentials. |
| `unverified` after sign-in | Use a full, stable, account-specific line from the landing dashboard. Changes to the portal, redirects, an unavailable course or a new semester may require re-enrollment. |
| Browser or network operation failed | Check connectivity and open the official portal normally. Retry after service returns. The previous marker is preserved. |
| Another session operation is in progress | Finish or close the current login. Windows releases the lock if the process stops. The lock filename can persist normally. |
| Configuration or local storage error | Check the override against `config/default.toml`, free space and current-user access to LocalAppData. The application rejects a linked private profile directory. |
| `sync` exits with code 3 | For an academic discovery mismatch, inspect `data/discovery/partial.json`. For a material failure, inspect the latest `sync_runs` and `material_errors` rows in SQLite. Verified course records remain available. |
| Assessment list unavailable for CL | BINUS explicitly directs the student to the other course components. The report records that message separately from academic completion. |

Manual reads exit after each run. Exit code 0 means the requested command succeeded, 1 indicates an operational error and 2 denotes an unverified auth check or invalid CLI invocation.

## Task Scheduler result 0x800710E0 on the Telegram Listener

`0x800710E0` (`ERROR_REQUEST_REFUSED`) is produced by Task Scheduler, not by this application. The Listener task uses `MultipleInstances=IgnoreNew` and has a 10-minute repeating trigger. While a listener is running, each repeat is refused, so a healthy task normally shows this code as its last result. The task `State` stays `Running`.

Treat the code as benign only when all of these hold at the same moment:

1. The task `State` is `Running` and exactly one listener launcher with its child `pythonw.exe -m binus_failsafe.telegram_listener` exists.
2. Their creation time precedes the refused trigger and is unchanged across successive triggers.
3. `telegram_listener.pid` matches the child process, and its `beat` is recent (the listener beats about every 55 seconds while long polling; the application treats more than 150 seconds as stale).
4. `binus.ps1 telegram-status` or the Telegram System screen shows a connected poll. On a build without the P1 transport health, this check is unavailable.

Observed 14 December 2026: the trigger at 23:08:07 advanced `LastRunTime` to 23:08:08 with the same code while PIDs 9372 and 12348 (created 20:18:08) kept running and the heartbeat was under a minute old. The code is not benign when the task is `Ready` rather than `Running`, no listener process exists, the heartbeat is stale or its pid is dead, or the code appears with other symptoms such as missed notifications. The Task Scheduler Operational log was disabled at that time, so no event history was available; enabling it is a configuration decision for the owner.
