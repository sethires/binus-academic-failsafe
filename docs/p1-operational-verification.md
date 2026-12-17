# P1 owner-assisted operational verification

Run these checks after explicit deployment authorization. Use a normal academic day away from urgent obligations. Record timestamps in WIB and keep message contents, course titles and account details private.

## Windows and network recovery

1. **Normal startup and sign-in.** Before an owner-planned restart, record the most recent verified sync and the next checkpoint from `binus.ps1 schedule-status`. Sign in to the usual Windows account. Confirm Task Scheduler shows one BINUS Telegram Listener instance, the dashboard loads, and `binus.ps1 telegram-status` reaches **Connected** after the first successful poll. Allow the listener's configured logon or 10-minute repeating trigger and one long-poll window of up to 65 seconds. When a checkpoint was due, confirm the Activity history shows one successful catch-up and the next one-shot checkpoint is armed. A restart without a missed checkpoint only verifies startup.
2. **Sleep across a checkpoint.** Pick a normal checkpoint without a time-sensitive obligation. The owner sleeps the laptop across it and resumes while signed in and online. Record the missed checkpoint and actual resume time. Confirm a verified catch-up runs when Windows next dispatches the task, the verified timestamp advances, and there is one active listener. Allow Windows scheduling delay and the configured retry/trigger intervals. The application keeps the existing no-wake policy. Class alerts whose window ended during sleep remain suppressed.
3. **Listener outage and interruption.** Prefer observation during a natural process exit or network interruption. To stage a drill, obtain separate approval before stopping the existing listener or interrupting any live execution. Check that the scheduled poll becomes the consumer while the listener is unavailable, and that the listener returns as one instance and resumes normal polling. For sync interruption, confirm that the previous snapshot stays available, the next eligible run records recovery, and no partial timetable drives Calendar reconciliation. Simulated process exit, stale heartbeat, interrupted sync and network recovery already have fixture coverage.
4. **Authentication.** Observe genuine credential expiry if it occurs. An authorization failure should show separately from a temporary poll error. The owner performs reauthorization in the official interface when required. Confirm a subsequent successful poll or sync clears the corresponding problem. Keep the pre-failure snapshot and pending work available during the interruption.

## Phone delivery

1. In the existing private bot chat, send `/status`. Note the request and reply times. Compare the System screen with the desktop Telegram card or `binus.ps1 telegram-status`.
2. Pick one naturally due Telegram class or deadline reminder and one existing Google Calendar class reminder. Confirm the dedicated calendar is visible and synced on the phone. Record the configured lead time, actual phone notification time and whether the phone was locked or in Do Not Disturb. Leave the production schedule as it is.
3. Compare the handset record with the Telegram outbox or Calendar event evidence. A Telegram send accepted by the API or a Calendar event containing a reminder is provider evidence. Record handset display or sound separately. Observe critical tiers and a real timetable change only when they arise naturally.

Phone alarm triggers remain off and the existing alarm test remains `failed`. This checklist covers ordinary notification receipt.
