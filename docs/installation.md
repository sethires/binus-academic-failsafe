# Installation and configuration (Windows)

Everything runs locally under your own Windows account. Nothing here needs access to anyone else's environment.

## 1. Prerequisites

| Need | Detail |
| --- | --- |
| Windows | Windows 10 or 11, 64-bit. The application uses Task Scheduler, Credential Manager (DPAPI) and PowerShell. Linux and macOS are not supported. |
| Python | **64-bit Python 3.14** exactly (`scripts\install.ps1` refuses other versions). Get it from python.org. |
| Browser | Microsoft Edge (installed). The application uses Playwright with Edge; no browser download is needed. |
| Git | To clone and contribute. |
| Account | Your own BINUS student account (needed for live use only; the offline tests need none). |
| Optional | A Telegram bot you create with BotFather; a Google Cloud project with a Desktop OAuth client for Calendar. |

## 2. Clone and install

```powershell
git clone <repository-url> BinusAcademicFailSafe
cd BinusAcademicFailSafe
.\scripts\install.ps1            # or: .\scripts\install.ps1 -Python 'C:\Path\To\Python314\python.exe'
```

`install.ps1` creates `.venv`, upgrades pip, installs the pinned `requirements.txt`, runs `pip check`, creates the
local data folders and runs `.\binus.ps1 doctor`. If PowerShell blocks scripts, run
`Set-ExecutionPolicy -Scope Process RemoteSigned` in that window first.

## 3. Configure

Defaults are in `config/default.toml`. Put your overrides in `config/local.toml` (ignored by Git). The usual ones:

```toml
[schedule]
daily_time = "08:00"      # Asia/Jakarta (WIB)
[telegram]
idle_seconds = 300
```

Personal data lives outside the repository: the Edge profile and the Telegram token/Google refresh token are kept in
`%LOCALAPPDATA%\BinusAcademicFailSafe` and Windows Credential Manager. Academic records are in `data\` (ignored by Git).
Never commit or share any of these.

## 4. First sign-in and sync

```powershell
.\binus.ps1 auth                  # sign in to BINUS in the Edge window; complete MFA there
.\binus.ps1 sync --read-only      # first verified read of courses and assessments
.\binus.ps1 priorities            # what is due
```

## 5. Optional: Telegram

Create a bot with BotFather, then run `.\binus.ps1 telegram-setup` (hidden token prompt) and open the one-time link
within three minutes. Then `.\binus.ps1 telegram-status`. See the README section **Pair your private Telegram bot**.

## 6. Optional: Google Calendar

Follow [google-calendar-setup.md](google-calendar-setup.md): create your own OAuth Desktop client, save its JSON
outside the repository, then `calendar-setup`, `calendar-authorize`, `calendar-status`. Class events are created first;
deadline events are opt-in (`calendar-preview`, then `calendar-enable-deadlines`).

## 7. Schedule it

> Run this only from your real installation. A development clone must never register tasks; see [CONTRIBUTING.md](../CONTRIBUTING.md#keeping-development-away-from-a-real-installation).

```powershell
.\scripts\register-tasks.ps1     # daily + sign-in sync, deadline checks, Telegram poll, listener
.\binus.ps1 schedule-status
.\scripts\remove-tasks.ps1       # undo
```

Open the dashboard by double-clicking `Dashboard.pyw` (or a shortcut to `.venv\Scripts\pythonw.exe Dashboard.pyw`).

## Run the offline tests

The tests use synthetic data and mocks. They need no BINUS account, network, database, Telegram or Google access. Run them
in a sandbox so that even a defect cannot write to your real profile:

```powershell
$sandbox = Join-Path $env:TEMP 'binus-test-sandbox'
New-Item -ItemType Directory -Force $sandbox | Out-Null
$env:LOCALAPPDATA = $sandbox; $env:APPDATA = $sandbox; $env:TEMP = $sandbox; $env:TMP = $sandbox
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"
```

(Setting the variables only affects that PowerShell window.) One module, `tests/test_telegram_windows.py`, exercises the
real Windows Credential Manager and Task Scheduler with uniquely named temporary entries. It is **skipped unless you set
`BINUS_SYSTEM_TESTS=1`**; run it only on a machine where that is acceptable, never in CI.

## Uninstall

`.\scripts\remove-tasks.ps1`, then delete the clone, `%LOCALAPPDATA%\BinusAcademicFailSafe`, and the Credential Manager
entries whose names start with `BinusAcademicFailSafe`.
