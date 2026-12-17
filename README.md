# BINUS Academic Fail-Safe

An independent, local Windows tool that helps a BINUS student not miss deadlines and classes. It periodically reads the
student's own Binusmaya/LMS account, keeps a local record, and reminds them through Telegram, Google Calendar and a desktop dashboard.

> **Unofficial and independent.** This project is not affiliated with, endorsed by or sponsored by Bina Nusantara University
> (BINUS), Binusmaya, Microsoft, Google or Telegram. It was written by a student for personal use. It operates only on the
> account of the person running it, in the official browser interface. Whether automated access is acceptable under the rules that
> apply to your account is **your** responsibility to check; see [DISCLAIMER](DISCLAIMER.md). License: [MIT](LICENSE).

## What it does
- **Reads** your courses, class sessions and assessments (read-only sync) into a local SQLite database, and detects new, changed and completed items. A failed or partial read keeps uncertain status and never assumes completion.
- **Reminds** you about deadlines and virtual classes through a private Telegram bot (daily summary, urgency-based notices, overdue items, sync-failure and stale-data alerts) and, optionally, Google Calendar events (classes, and opt-in deadline events with 24 h and 1 h popups).
- **Schedules itself** with Windows Task Scheduler: a daily sync at a configurable time, a catch-up at sign-in, and retries after failures.
- **Shows** a desktop dashboard and tray icon with deadlines, overdue history, class schedule, sync history and system status.
- **Optional study helper:** a *Process All* batch can open course slides and videos so that BINUS records them as completed. It acts on the LMS (not read-only) and runs only when you start it; read the disclaimer and your university's rules before using it.

## Requirements
Windows 10/11 (64-bit), **Python 3.14 (64-bit)**, Microsoft Edge, and your own BINUS account. Optional: a Telegram bot created through BotFather, and a Google Cloud OAuth client for Calendar. Everything runs on your machine; no data is sent to the project authors, and Microsoft credentials are never stored by the application.

## Quick start
```powershell
git clone https://github.com/sethires/binus-academic-failsafe.git
cd binus-academic-failsafe
.\scripts\install.ps1
.\binus.ps1 auth              # sign in to BINUS in the Edge window
.\binus.ps1 sync --read-only  # first verified read
.\binus.ps1 priorities        # what is due
```
Full steps, Telegram and Calendar setup, scheduling, offline tests and uninstalling: **[docs/installation.md](docs/installation.md)**.
Settings live in `config/default.toml`; put overrides in `config/local.toml` (ignored by Git).

## Limitations
- Windows only (Task Scheduler, Credential Manager, DPAPI backups, PowerShell). Python 3.14 is required.
- It depends on the current Binusmaya page layout and behavior. A BINUS change can break reads; the application then reports a classified failure rather than guessing.
- The computer must be on and signed in to sync. Missed runs are caught up at the next sign-in or wake, not while the computer is off.
- Classroom material reads can time out intermittently; assessment data stays separately verified and the partial status is shown.
- Phone alarms are experimental and disabled by default ([phone-alarm-feasibility](docs/phone-alarm-feasibility.md)).
- Maintenance-only: bug fixes, reliability and documentation. There is no feature roadmap.
- It is not a replacement for checking deadlines in BINUS itself.

## Documentation
[Installation](docs/installation.md) · [Operations](docs/operations.md) · [Architecture](docs/architecture.md) · [Troubleshooting](docs/troubleshooting.md) ·
[Backup and recovery](docs/backup-recovery.md) · [Deployment preflight](docs/deployment-preflight.md) · [Google Calendar setup](docs/google-calendar-setup.md) ·
[Dependencies and licenses](docs/dependencies.md) · [Security policy](SECURITY.md) · [Disclaimer](DISCLAIMER.md)

## Contributing
Contributions that fix bugs, improve reliability, portability, documentation or tests are welcome; new features need prior agreement in an Issue.
Read [CONTRIBUTING.md](CONTRIBUTING.md) first. In short: use synthetic data only, never run development code against your real
installation (work in a separate clone), run the offline tests in the sandbox described in the installation guide, and open a pull request
that passes CI. Contributions are licensed under the MIT License. Report security problems as described in [SECURITY.md](SECURITY.md), not in Issues.

## License
[MIT](LICENSE), Copyright (c) 2026 Sethires. Third-party dependencies keep their own licenses: [docs/dependencies.md](docs/dependencies.md).

---

## Using the dashboard

Double-click **BINUS Dashboard** on the Windows desktop. The top strip shows **Data** (are deadlines, classes and materials current), **Sign-in**, **Updates** (automatic updates), **Telegram** and **Calendar** status. Switch between **Deadlines**, **Study**, **Courses**, **Activity** and **Tools** with Ctrl+1 through Ctrl+5 or with Left and Right on the tab row. **Sync now** reads BINUS and updates the local records. **Refresh** or **F5** rereads local records and task state. The dashboard refreshes every five minutes while visible, pauses when minimized and follows Windows display scaling.

| To do this | Where to go |
| --- | --- |
| See what is due | **Deadlines → To do** lists unfinished work, overdue items first. Rows are shaded: red overdue, orange within 24 hours, yellow within 3 days. The counters above the list filter by band. **Opens** tells you where a row leads: **Assignment page** is a verified direct link; **Classroom** or **Class list (no direct link)** is the fallback because BINUS exposes no direct page for that item. Double-click a row or press **Enter** to open it, right-click for other destinations, or **Details** for instructions and dated history. |
| Process study materials | Open **Study**. **BINUS status** is the completion BINUS records, and **Processing** says whether Process All can handle the item now. Use **Process All**, **Process Documents**, **Process Slides**, **Process Lecture Notes** or **Process Videos**. The worker verifies the native PowerPoint or PDF viewer and then reads BINUS progress. **See reasons** lists unresolved items. **Open file** and **Show in folder** work on any row with a saved copy. |
| Verify a material you reviewed | Right-click the material and choose **Review completion…**. After reviewing it, **Mark reviewed in BINUS** asks you to confirm before using the exact row’s native **Mark as complete** control, if offered. **Verify this material** only refreshes that item's status. |
| Process future materials | Enable **Process new materials automatically** (top right of the Study page) to queue new standalone documents after the academic sync has found them. Videos follow the existing streaming rules. This setting starts off. |
| Control a batch | **Pause**, **Resume**, **Cancel** and **Retry Failed** appear while they apply. **Pause** closes the batch browser after checking the current classroom. **Resume** rechecks unfinished work and reopens the interrupted item. **Cancel** stops this batch. Closing the dashboard lets the current batch continue. |
| Retries | Each item gets up to 3 attempts. Temporary loading, network, navigation and rendering problems, and slides or videos that BINUS does not yet show as completed, are retried after a short wait (3 s, then 8 s) and after BINUS’s status is read again; an item BINUS already shows as completed is never processed again. Permanent restrictions, unsupported files, stated viewing requirements and lecture notes or supporting files that need your **Review & complete** are not retried. Final reasons under **See reasons** say how many attempts were used. |
| Videos | If BINUS states a rule such as watching the whole video, the video plays naturally to the end. If it states none and the player allows seeking, Process All moves to one second before the end, plays that last second at normal speed and then asks BINUS for the status. If seeking is blocked or BINUS does not confirm completion, the video becomes **Review Required** under **See reasons**; it is never replayed in full. |
| Find missed work | **Deadlines → Overdue history** keeps past deadlines with the dated evidence that the item was unfinished. Unfinished overdue items also stay at the top of **To do**. |
| Find course materials | **Study** lists every discovered lecture note, slide, video and supporting resource with its BINUS status. Use **Open in BINUS** to read it in the LMS. Nothing is downloaded. |
| Use Telegram | Send `/menu` to your private bot for the interactive dashboard (see **Telegram** below). **Tools → Telegram** lists the commands and lets you copy them. |
| Check automation | The top strip shows data freshness, sign-in, automatic updates, Telegram and Calendar state. **Activity** shows sync attempts and results. **Tools → Monitoring** holds sign-in, diagnostics and scheduling. |
| Check storage | **Tools → Storage → Disk usage** reports the size of managed data, the browser profile and the virtual environment. |

Press **Ctrl+F** to search the open list (the course code also matches). The dashboard remembers each list's search while the window is open.

A rendered PDF can remain **In progress** in BINUS. In **Study Materials → Review & complete…**, select the lecture notes and supporting materials you reviewed, then choose **Confirm selected as reviewed in BINUS** once. The worker uses each verified native confirmation and reads the result from BINUS. Supporting readings can have a native row control even when they lack a document viewer. Unverified Word attachments remain visible for manual review.

The **Refresh BINUS progress** button on the Study page runs the regular read-only academic sync, which updates completion status. There is no separate study-session viewer.

After each viewer attempt the batch rereads that classroom's resource catalog and checkpoints the result in SQLite before advancing. **Checked** includes materials held for review. **Remaining** includes every item awaiting BINUS confirmation. A duration label alone leaves the viewing requirement unresolved. An explicit permitted playback speed is used when the player supports it. The ETA uses observed processing times by material type and appears when there are enough samples. A stalled video records its playback position and player state. The worker can retry an individual viewer once after checking BINUS. A full-screen activity, configured high CPU/GPU load or an academic sync coming due can defer a batch. Existing scheduled checks or **Resume** restart it.

The study list tracks session availability, resource availability, and LMS progress separately. The processing queue requires both a currently enabled session and an open, published resource; a stale resource flag cannot make a disabled or unverified session eligible. Disabled session tabs and published resources marked closed stay out of unfinished counts and processing; a later sync reevaluates them and acquires materials when they become available. Observed session end times and resource due dates are normalized to Asia/Jakarta; neither is treated as a release date.

### Measure an actual sync

Run `.\.venv\Scripts\python.exe scripts\benchmark_sync.py` in the project folder. It performs the ordinary authenticated read-only sync and reports elapsed time, sampled CPU, peak summed working set, and surviving observed processes. A failed or partial sync keeps its normal exit code. The measurements cover this worker and its descendants, including dedicated Edge processes. Separate Telegram tasks and the dashboard are outside that measurement.

Add `--study` to benchmark a real **Process All** batch instead. This starts the same worker as the dashboard and saves the measurements, material titles, LMS statuses and reasons under `data/study-reports` on this laptop.

Hover over a BINUS icon in the Windows notification area to see its timestamped CPU and RAM sample for the app and the laptop. The icon samples once at startup. Right-click it and select **Refresh CPU and RAM** for a new reading.

A Windows utility for a BINUS Online student. It reuses a private Edge session to read the current period's courses, class sessions, and student assessment lists, including forum and attendance entries listed there.

## First login

Open PowerShell in this project and run:

```powershell
.\scripts\install.ps1
.\binus.ps1 auth
```

1. Sign in to BINUS in the Edge window. Complete any Microsoft MFA challenge there. If Edge offers to save a password, decline.
2. When the enrolled-course chart appears, the app recognizes a course label, closes Edge and reopens the profile to check it. If the dashboard layout differs, highlight one entire enrolled course line, switch to the PowerShell window and press Enter.
3. The result `dashboard_marker_verified` confirms that the reopened profile shows the saved dashboard marker. Normal reads reuse that profile. When Microsoft requests reauthentication, run `.\binus.ps1 auth` and complete number matching directly in Authenticator.

The default login window lasts 15 minutes. Press Esc in the console to cancel. Restart the command if it times out. If using an explicitly located interpreter, install with `.\scripts\install.ps1 -Python 'C:\path\to\python.exe'`.

## Commands available now

| Command | Result |
| --- | --- |
| `.\binus.ps1 doctor` | Validate settings and report the Python, SQLite and Playwright versions. |
| `.\binus.ps1 auth --dry-run` | Show the target portal without opening Edge or creating a profile. |
| `.\binus.ps1 auth-check` | Reopen the profile, visit the LMS and verify the enrolled dashboard marker. |
| `.\binus.ps1 storage` | Report academic file bytes counted once per underlying file, plus browser and environment storage separately. |
| `.\binus.ps1 sync --read-only` | Verify course and assessment records, commit them to SQLite and record course material metadata. No files are downloaded. Read-only applies to LMS academic actions. |
| `.\.venv\Scripts\python.exe -m binus_failsafe study-batch --dry-run` | Refresh currently visible classroom catalogs and preview Process All eligibility without changing the production database, downloading files, opening viewers, or performing completion/submission actions. A redacted navigation telemetry summary is retained. |
| `.\binus.ps1 sync --dry-run` | Preview scope without opening the LMS or writing a report. |
| `.\binus.ps1 schedule-status` | Show the last worker result, next daily discovery and the next deadline or retry in Jakarta time. |
| `.\binus.ps1 priorities` | Show unresolved obligations from the latest verified snapshot, with deadline, urgency and LMS status. |
| `.\binus.ps1 telegram-setup` | Pair your private bot with your Telegram account using a local, hidden token prompt. |
| `.\binus.ps1 telegram-status` | Show pairing, polling interval and unconfirmed deliveries. |
| `.\binus.ps1 telegram-poll` | Run one Telegram check immediately. |
| `.\.venv\Scripts\python.exe -m binus_failsafe.telegram_listener` | Run the long-poll listener in the foreground. Normally the task `BINUS Academic Fail-Safe - Telegram Listener` runs it. |
| `.\scripts\register-tasks.ps1` | Install or update this account's Windows tasks after a successful read-only sync. |
| `.\scripts\remove-tasks.ps1` | Disable scheduled execution and remove this installation's Windows tasks. Manual sync stays available. |
| `.\.venv\Scripts\python.exe -m unittest discover -s tests -v` | Test authentication, discovery, storage, missed-run recovery and deadline priorities. |

## Local records and files

### SQLite and course materials

Open `data/database/academic.sqlite3` with a SQLite reader. The `assignments` table includes the latest observed deadline, LMS status and verification time. `assignment_history` records deadline and status changes. A partial assessment read preserves earlier verified records. `sync_runs` and `material_errors` track the assessment snapshot and the later classroom and material metadata pass. Exit code 3 indicates a partial run.

Earlier phases saved course documents under `data/materials` and recorded them in the `blobs`, `sources`, `material_versions` and related tables. The reference library was removed in Phase G1: the app no longer downloads, validates, deduplicates or removes those files, and it never deletes them. Existing files and records stay in place and can be removed manually when no longer wanted. The `materials` table now holds metadata only (title, category, session, unsigned source link, last seen).


Copy individual settings from [the defaults](config/default.toml) to `config/local.toml` to override them. Supported navigation timeouts are 1–120 seconds and manual login timeouts are 1–60 minutes. The project uses Asia/Jakarta for academic time.

## Scheduled operation

The daily discovery runs at **08:00 WIB** by default. The same Windows task checks for missed work at sign-in. A separate one-time trigger runs at the next due-day midnight, six-hour check, or one-hour check across all unresolved deadlines. Several missed checkpoints are satisfied by a single full read. At login, a current database with no missed checkpoints avoids opening Edge. The daily event still discovers newly published work with an empty or fully completed assignment list.

Each read-only browser sync writes one bounded, structured navigation summary under `logs/`, including its operation ID and start/end duration, main-frame navigation and reload counts, redacted unique/repeated routes, and elapsed time by navigation reason. Query strings and fragments are removed, and opaque path identifiers are replaced. Detailed per-event records are off by default; enable them with `[diagnostics] navigation_detail = true` in `config/local.toml`. The logger retains at most 100 operation files and 200 detailed events per operation; it never records cookies, authentication state or academic titles.

Both tasks use the signed-in Windows account and below-normal priority. Wake timers are disabled. Windows can catch up after the laptop becomes available. The worker returns after its check, shares the manual sync's execution lock, and leaves a pending flag if shutdown interrupts it.

Adjust `[schedule]` in `config/local.toml` and rerun `.\scripts\register-tasks.ps1` to apply trigger changes immediately. Optional CPU and GPU deferral thresholds are percentages. Zero disables each measurement. When enabled, a busy laptop defers ordinary work in ten-minute steps for up to 30 minutes by default. An approaching six-hour or one-hour deadline takes precedence.

The default urgency bands are upcoming (over 72 hours), approaching (up to 72), high (up to 24), emergency (up to 6), critical (up to 1), and expired (at or past due). Unknown status or a missing deadline requires verification. Completed, submitted, and cancelled rows drop out of deadline scheduling after a successful refresh. Eligible deadline-day work is flagged for human review. Emergency and critical checks record local notices and request a Windows notification. Windows notification settings govern their display.

## Pair your private Telegram bot

1. Create a dedicated bot with `/newbot` in the official BotFather chat. Open PowerShell in the project and run `.\binus.ps1 telegram-setup`. Enter its token at the hidden prompt. [Telegram BotFather](https://t.me/BotFather)
2. Open the one-time link printed in that console in your own Telegram account and press **Start** within three minutes. Keep the link private. The application records the matching private user's numeric ID, stores the token in Windows Credential Manager and sends a connection confirmation.
3. Send `/menu` in the private chat. To check immediately, run `.\binus.ps1 telegram-poll`. The Windows task checks every 5 minutes. Change `idle_seconds` in the `[telegram]` section of `config/local.toml`. The Telegram worker leaves the laptop asleep and uses SQLite without starting Edge.

The bot sends daily summaries (including classes in the next three days), new assignments, deadline changes, approaching and urgent deadlines, and observed completion updates. Virtual classes get their own reminders, about a day, an hour and ten minutes before the confirmed start time. Deadline warnings show the BINUS status and when it was checked. The bot also reports sync failures, required interactive sign-in and storage pressure. The private chat accepts `/today`, `/upcoming`, `/courses`, `/storage` and `/sync`. The last command requests the existing read-only academic worker.

The Edge profile lives in `%LOCALAPPDATA%\BinusAcademicFailSafe\edge-profile` under your Windows account. Keep that folder and local academic reports private. Manual syncs require no Telegram token or paid service. The assessment report covers the current period's assessment lists. The dashboard's separate resource to-do list and announcements are outside its coverage.

[Architecture and sources](docs/architecture.md) · [Troubleshooting](docs/troubleshooting.md)

## Telegram

`/menu` opens a dashboard in your private chat. It edits one message in place and uses inline buttons.

- **Home** shows whether your data is up to date, what is due today, upcoming and overdue counts, the next virtual class and anything running. **Today** lists what is due and which classes you have, in separate sections. A partly updated or outdated state says what is still current and what could not be updated. **System** adds connections, the next automatic update and a Details page. Buttons: Today, Deadlines, Classes, Courses, Study, System, Sync now, Calendar.
- Lists are paged five at a time. Tap an item for its details and a link to open it in BINUS. Browsing reads saved data only and never starts a sync.
- **Study** shows progress. When idle, choose **Process All**, **Documents**, **Slides**, **Lecture Notes** or **Videos**, then confirm **Yes** to start. Active batches offer **Pause**, **Resume**, **Cancel** with batch-specific confirmation, and **Retry failed** as applicable. Telegram and the desktop dashboard use the same worker.
- **Sync now** asks the existing scheduler for a read-only sync. It is refused while one runs, when scheduling is off, or within 90 seconds of a previous request.
- Deadline notices have Details, Open assignment, Acknowledge and Remind me later (30 min, 1 h, 3 h). Class notices add Open classroom and Schedule. Failure notices have Details, System and Try again now. **Set reminder** offers fixed offsets or **Pick a day and time** with buttons; the typed `/remind <number> <YYYY-MM-DD> <HH:MM>` form still works. The partly-updated notice is sent at most once a day. Acknowledge only marks that one notice; it never changes the academic record and later reminders are unaffected. A snoozed reminder is delivered by the five-minute check, so it works even if the listener is down.
- Only your paired account in its private chat is served. Every other sender, group chat and repeated update is ignored.

Two Windows tasks cooperate. **Telegram Listener** runs one small background process (no browser, about 45 MB) that waits on Telegram and answers taps in about a second. It restarts at sign-in and every 10 minutes if it is not running (`schedule-install` registers it, `schedule-remove` deletes it). **Telegram** (every 5 minutes, unchanged) evaluates academic reminders and delivers them. While the listener's heartbeat is fresh the five-minute task does not read updates, so there is a single consumer; if the listener stops, the five-minute task answers commands itself, as before.
