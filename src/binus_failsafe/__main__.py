import argparse
import json
from contextlib import closing
from datetime import datetime
from importlib.metadata import version
import os
from pathlib import Path
import sqlite3
import sys

from playwright.sync_api import Error as BrowserError

from .authentication import Session, check, enroll
from .database import DATA, database
from .discovery import DiscoveryError, WIB
from .material_sync import sync
from .materials import MaterialError, managed_size
from .priority import active_rows, priority
from .scheduler import SchedulerError, dispatch, install, native, remove, schedule, state
from . import telegram
from .telegram_api import TelegramError, pair
from .settings import ROOT, load_settings
from .state import BusyError, Landmark, execution_lock, private_root, safe_dir


def measure(directory):
    total = 0
    for base, dirs, files in os.walk(directory, followlinks=False):
        parent = Path(base)
        dirs[:] = [name for name in dirs if not (parent / name).is_junction()
                   and not (parent / name).is_symlink()]
        for name in files:
            path = parent / name
            if not path.is_symlink():
                total += path.stat().st_size
    return total


def calendar_command(args, directory):
    import time
    from . import calendar_sync as cs, google_auth
    with database() as db:
        if args.command == "calendar-setup":
            if args.client_file:
                client = google_auth.save_client(args.client_file)
                with db:
                    db.execute("UPDATE calendar_account SET status='needs_authorization',detail='' WHERE id=1")
                print(f"Stored the OAuth client ({client[:12]}...) in Windows Credential Manager. Delete the downloaded JSON file now.")
            if args.consent:
                cs.set_pref(db, "consent", args.consent)
                print(f"Consent screen status recorded as {args.consent}.")
            if not args.client_file and not args.consent:
                print("Use --client-file <json> and/or --consent personal|testing|production. See docs/google-calendar-setup.md.")
                return 2
            return 0
        if args.command == "calendar-authorize":
            google_auth.authorize()
            with db:
                db.execute("UPDATE calendar_account SET status='ok',detail='',authorized_at=?,notified='ok' WHERE id=1", (time.time(),))
            print("Authorized. Run calendar-run (or tap Schedule in Telegram) to create the BINUS Academic Schedule calendar.")
            return 0
        if args.command == "calendar-run":
            if not cs.job_busy(db):
                cs.enqueue(db, "refresh")
            with execution_lock(directory / "calendar"):
                while (job := cs.process(db, cs.make_api)):
                    print(f"job {job['id']} {job['kind']}: {job['state']}")
                    print(json.loads(job["result"] or "{}").get("summary", ""))
            return 0
        if args.command in ("calendar-health", "calendar-preview", "calendar-enable-deadlines", "calendar-disable-deadlines"):
            from . import calendar_deadlines
            if args.command == "calendar-preview":
                print(calendar_deadlines.preview_text(db, datetime.now(WIB)))
                return 0
            if args.command == "calendar-disable-deadlines":
                cs.set_pref(db, "deadlines", 0)
                print("Deadline events are disabled. Existing events stay in the Calendar.")
                return 0
            healthy, detail = calendar_deadlines.token_health(db)
            print(("Calendar token healthy: " if healthy else "Calendar token NOT healthy: ") + detail)
            if args.command == "calendar-enable-deadlines" and healthy:
                cs.set_pref(db, "deadlines", 1)
                print("Deadline events are enabled. They are created after the next usable verified sync.")
            return 0 if healthy else 2
        line, detail = cs.status_text(db)
        print(line + chr(10) + detail)
        print("Authorization stored:", google_auth.has_refresh_token())
        return 0


def main():
    parser = argparse.ArgumentParser(prog="binus", description="BINUS Academic Fail-Safe")
    parser.add_argument("command", choices=("doctor", "auth", "auth-check", "sync", "storage", "priorities",
                                           "scheduled", "schedule-install", "schedule-remove", "schedule-status",
                                           "telegram-setup", "telegram-status", "telegram-poll","study-batch","study-check","study-reviewed",
                                           "calendar-setup","calendar-authorize","calendar-status","calendar-run",
                                           "calendar-health","calendar-preview","calendar-enable-deadlines","calendar-disable-deadlines"))
    parser.add_argument("--client-file",help="Desktop-app OAuth client JSON downloaded from Google Cloud (calendar-setup).")
    parser.add_argument("--consent",choices=("personal","testing","production"),help="Google OAuth mode: personal (no expiry warning), testing (warns from day 5) or production.")
    parser.add_argument("--batch-id",help=argparse.SUPPRESS)
    parser.add_argument("--material",help="Selected Study Materials record identifier.")
    parser.add_argument("--reviewed-material",action="append",default=[],help="Exact material the owner confirmed reviewing.")
    parser.add_argument("--mark-reviewed",action="store_true",help="Confirm you reviewed the selected study material.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview scope; study-batch checks catalogs without opening material viewers.")
    parser.add_argument("--read-only", action="store_true",
                        help="Discover without completion actions.")
    args = parser.parse_args()
    settings = load_settings()
    directory = private_root()
    if args.command=="study-batch":
        from .study_batch import dry_run, run
        if args.dry_run:
            path = (DATA/"database"/"academic.sqlite3").resolve()
            if not path.is_file():
                raise DiscoveryError("Run a complete read-only sync before a Process All dry-run.")
            with execution_lock(directory),closing(sqlite3.connect(
                    path.as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                return dry_run(db,directory,settings)
        with database() as db:
            return run(db,directory,settings,args.batch_id)
    if args.dry_run:
        print(f"Dry run: {args.command}. Portal {settings.entry_url}. No browser or state changes.")
        return 0
    if args.command=="study-reviewed":
        if args.read_only:
            parser.error("study-reviewed requires owner-approved completion actions.")
        from .study_review import run
        with execution_lock(directory),database() as db:
            return run(db,directory,settings,args.reviewed_material)
    if args.command=="study-check":
        from .study_session import check_selected
        with execution_lock(directory), database() as db:
            return check_selected(db,directory,settings,args.material,
                                  mark_reviewed=args.mark_reviewed and not args.read_only)
    if args.command == "doctor":
        print(f"Python {sys.version.split()[0]} | Playwright {version('playwright')} | SQLite {sqlite3.sqlite_version}")
        print(f"Portal {settings.entry_url} | navigation {settings.navigation_seconds}s | login {settings.login_minutes} min")
        print("Academic timezone Asia/Jakarta | read-only discovery | dedicated profile under LocalAppData")
        return 0
    if args.command.startswith("calendar-"):
        return calendar_command(args, directory)
    if args.command.startswith("telegram-"):
        with database() as db:
            if args.command == "telegram-status":
                current = telegram.account(db)
                print("Owner paired." if current else "Telegram is unpaired. Run telegram-setup.")
                if current:
                    _, label, detail = telegram.transport_health(db, datetime.now(WIB))
                    print(f"Telegram: {label} · {detail}")
                    print(f"Registered poll interval: {current['poll_seconds']} seconds")
                    for event in db.execute("SELECT event,body FROM telegram_outbox WHERE sent=2"):
                        print(f"Unconfirmed Telegram delivery: {event['body'][:150]}")
                return 0
            safe_dir(directory)
            with execution_lock(directory / "telegram"):
                if args.command == "telegram-setup":
                    pair(db)
                    telegram.configure_poll(db, settings, force=True)
                telegram.poll(db, settings)
                return 0
    if args.command == "storage":
        for label, path in (("Managed academic data", ROOT / "data"), ("Browser profile", directory / "edge-profile"),
                            ("Virtual environment", ROOT / ".venv")):
            size = managed_size(path) if path == ROOT / "data" else measure(path)
            from .status_report import human_size
            print(f"{label}: {human_size(size)}")
        return 0
    if args.command == "auth" and not sys.stdin.isatty():
        print("Run auth in an interactive Windows console.")
        return 2
    if args.command == "auth-check" and not directory.exists():
        print(Session.UNKNOWN.value, "— initial login required")
        return 2
    if args.command in ("priorities", "schedule-status"):
        with database() as db:
            now = datetime.now(WIB)
            if args.command == "schedule-status":
                control = state(db)
                reason, _, daily = schedule(db, now, settings.schedule)
                print(f"Enabled: {bool(control['enabled'])} | last result: {control['last_result']} | finished: {control['last_finished']}")
                if control["enabled"]:
                    print(f"Next daily: {daily.isoformat()} | next one-shot: {control['alarm_at']} | currently due: {reason or 'no'}")
            else:
                last = db.execute("SELECT observed_at FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
                print("Verified academic snapshot:", last[0] if last else "none")
                for row in active_rows(db):
                    tier = priority(row, now, settings.schedule)
                    if tier != "resolved":
                        print(f"{tier:11} {row['due'] or 'unknown deadline'} | {row['course_code']} | {row['title']} | {row['status']}")
        return 0
    with execution_lock(directory):
        if args.command in ("sync", "scheduled", "schedule-install", "schedule-remove"):
            if args.command=="sync" and args.read_only:
                return sync(directory,settings,read_only=True)
            with database() as db:
                if args.command == "schedule-install":
                    install(db, settings.schedule, datetime.now(WIB))
                    telegram.configure_poll(db, settings, force=True)
                    if telegram.account(db):
                        native("Listener")
                        native("RunListener")
                    print("Registered the current user's daily and login schedule.")
                    return 0
                if args.command == "schedule-remove":
                    remove(db)
                    print("Removed the project's scheduled tasks.")
                    return 0
                def refresh():
                    try:
                        result = sync(directory, settings)
                    except Exception as exc:
                        if telegram.account(db):
                            last = db.execute("SELECT observed_at FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
                            attempt = state(db)["failures"] + 1
                            kind, message = telegram.failure_notice(
                                exc, attempt, f"{datetime.fromisoformat(last[0]):%d %b %H:%M} WIB" if last else "")
                            with db:
                                telegram.queue(db, f"failure:{datetime.now(WIB).date()}:{kind}:{min(attempt, 3)}", message, "failure")
                        raise
                    if result and telegram.account(db):
                        latest = db.execute("SELECT observed_at,material_errors FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
                        with db:
                            # One partial notice a day: later partial retries repeat the same news.
                            from .status_report import report as health_report
                            telegram.queue(db, "partial:" + str(datetime.now(WIB).date()),
                                           telegram.partial_notice(latest["observed_at"] if latest else None,
                                                                   latest["material_errors"] if latest else 0,
                                                                   state(db)["failures"] + 1,
                                                                   health_report(db, datetime.now(WIB))["missed"]), "failure")
                    return result
                try:
                    return dispatch(db, settings.schedule, refresh, manual=args.command == "sync")
                finally:
                    if telegram.account(db) and state(db)["enabled"]:
                        try:
                            native("RunTelegram")
                        except SchedulerError:
                            print("Telegram task could not start immediately. Messages are available to the next poll.")
        if args.command == "auth":
            result = enroll(directory, settings)
        else:
            result = check(directory, settings, Landmark.load(directory))
    print(result.value)
    return 0 if result == Session.OBSERVED else 2


if __name__ == "__main__":
    try:
        command = sys.argv[1] if len(sys.argv) > 1 else ""
        if command in ("sync", "scheduled", "telegram-poll","study-batch") and "--dry-run" not in sys.argv:
            from .activity import active
            label = {"sync":"Academic sync", "scheduled":"Scheduled academic check", "telegram-poll":"Telegram check",
                     "study-batch":"Processing study materials"}[command]
            with active(label):
                code = main()
            if code==0 and command in ("sync","scheduled") and "--read-only" not in sys.argv:
                from .study_jobs import connection, request
                try:
                    with connection() as db:
                        request(db,"Scheduled")
                except (OSError,sqlite3.Error):
                    print("Study queue unavailable. The next scheduled check can retry.")
            sys.exit(code)
        else:
            sys.exit(main())
    except BusyError:
        sys.exit("Another session operation is in progress.")
    except (DiscoveryError, MaterialError, SchedulerError, TelegramError) as exc:
        sys.exit(str(exc))
    except BrowserError:
        sys.exit("Browser or network operation failed. Session is unverified. See docs/troubleshooting.md.")
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        sys.exit("Configuration or local storage error. See docs/troubleshooting.md.")
