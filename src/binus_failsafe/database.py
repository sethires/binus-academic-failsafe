"""Local academic history. Only complete, cross-checked snapshots enter these tables."""

from contextlib import contextmanager, closing
from pathlib import Path
import sqlite3

from .settings import ROOT
from .materials import guarded

DATA = ROOT / "data"


def data_root(db):
    return Path(db.execute("PRAGMA database_list").fetchone()[2]).parent.parent
SCHEMA = """
CREATE TABLE IF NOT EXISTS periods(
 id TEXT PRIMARY KEY, code TEXT NOT NULL, title TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS courses(
 period_id TEXT REFERENCES periods, code TEXT, title TEXT NOT NULL, PRIMARY KEY(period_id,code));
CREATE TABLE IF NOT EXISTS classes(
 id TEXT PRIMARY KEY, period_id TEXT NOT NULL, course_code TEXT NOT NULL, lms_course_id TEXT NOT NULL,
 component TEXT, section TEXT, source_url TEXT, last_seen TEXT NOT NULL,
 FOREIGN KEY(period_id,course_code) REFERENCES courses);
CREATE TABLE IF NOT EXISTS sessions(
 class_id TEXT REFERENCES classes, id TEXT NOT NULL, number TEXT, end_raw TEXT, last_seen TEXT NOT NULL,
 PRIMARY KEY(class_id,id));
CREATE TABLE IF NOT EXISTS session_availability(
 class_id TEXT, session_id TEXT, state TEXT NOT NULL, end_at TEXT, observed_at TEXT NOT NULL,
 PRIMARY KEY(class_id,session_id),
 FOREIGN KEY(class_id,session_id) REFERENCES sessions ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS session_schedule(
 class_id TEXT, session_id TEXT, start_raw TEXT, start_at TEXT, end_raw TEXT, end_at TEXT,
 delivery_mode TEXT, status TEXT NOT NULL DEFAULT 'Unverified', observed_at TEXT,
 PRIMARY KEY(class_id,session_id),
 FOREIGN KEY(class_id,session_id) REFERENCES sessions ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS assignments(
 pk INTEGER PRIMARY KEY, class_id TEXT NOT NULL REFERENCES classes, lms_id TEXT NOT NULL, session_id TEXT,
 session_key TEXT GENERATED ALWAYS AS (coalesce(session_id,'')) STORED, title TEXT NOT NULL, category TEXT,
 mode TEXT, starts TEXT, due TEXT, raw_status TEXT, status TEXT NOT NULL, restricted INTEGER,
 source_url TEXT NOT NULL, last_seen TEXT NOT NULL, instructions TEXT,
 UNIQUE(class_id,lms_id,session_key), FOREIGN KEY(class_id,session_id) REFERENCES sessions);
CREATE TABLE IF NOT EXISTS assignment_history(
 seq INTEGER PRIMARY KEY, assignment_pk INTEGER NOT NULL REFERENCES assignments, observed_at TEXT,
 due TEXT, status TEXT, raw_status TEXT);
CREATE TRIGGER IF NOT EXISTS initial_observation AFTER INSERT ON assignments BEGIN
 INSERT INTO assignment_history(assignment_pk,observed_at,due,status,raw_status)
 VALUES(new.pk,new.last_seen,new.due,new.status,new.raw_status); END;
CREATE TRIGGER IF NOT EXISTS changed_observation AFTER UPDATE ON assignments
 WHEN old.due IS NOT new.due OR old.status IS NOT new.status OR old.raw_status IS NOT new.raw_status BEGIN
 INSERT INTO assignment_history(assignment_pk,observed_at,due,status,raw_status)
 VALUES(new.pk,new.last_seen,new.due,new.status,new.raw_status); END;
CREATE TABLE IF NOT EXISTS sync_runs(
 id INTEGER PRIMARY KEY, observed_at TEXT NOT NULL, material_status TEXT NOT NULL DEFAULT 'pending',
 checked_sessions INTEGER NOT NULL DEFAULT 0, material_errors INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS overdue_observations(
 assignment_pk INTEGER REFERENCES assignments, due TEXT, observed_at TEXT NOT NULL,
 PRIMARY KEY(assignment_pk,due));
CREATE TABLE IF NOT EXISTS sync_attempt_log(
 id INTEGER PRIMARY KEY,started TEXT NOT NULL,finished TEXT,origin TEXT NOT NULL,
 outcome TEXT NOT NULL,previous_run INTEGER NOT NULL,run_id INTEGER REFERENCES sync_runs);
CREATE TABLE IF NOT EXISTS blobs(sha256 TEXT PRIMARY KEY, size INTEGER NOT NULL, path TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS sources(url TEXT PRIMARY KEY, etag TEXT, modified TEXT, sha256 TEXT REFERENCES blobs);
CREATE TABLE IF NOT EXISTS source_stamps(url TEXT PRIMARY KEY REFERENCES sources, stamp TEXT NOT NULL, sha256 TEXT REFERENCES blobs);
CREATE TABLE IF NOT EXISTS materials(
 pk INTEGER PRIMARY KEY, class_id TEXT NOT NULL, session_id TEXT NOT NULL, lms_id TEXT NOT NULL,
 assignment_pk INTEGER REFERENCES assignments, title TEXT NOT NULL, category TEXT NOT NULL, source_url TEXT,
 last_seen TEXT NOT NULL, sha256 TEXT REFERENCES blobs, UNIQUE(class_id,session_id,lms_id),
 FOREIGN KEY(class_id,session_id) REFERENCES sessions);
CREATE TABLE IF NOT EXISTS material_versions(
 material_pk INTEGER REFERENCES materials, sha256 TEXT REFERENCES blobs, path TEXT NOT NULL, acquired_at TEXT NOT NULL,
 PRIMARY KEY(material_pk,sha256));
CREATE TABLE IF NOT EXISTS material_errors(run_id INTEGER REFERENCES sync_runs, scope TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS failed_downloads(run_id INTEGER REFERENCES sync_runs, material_pk INTEGER REFERENCES materials,
 reason TEXT NOT NULL, PRIMARY KEY(run_id,material_pk));
CREATE TABLE IF NOT EXISTS transfer_totals(run_id INTEGER PRIMARY KEY REFERENCES sync_runs, files_received INTEGER NOT NULL,
 bytes_received INTEGER NOT NULL, unchanged INTEGER NOT NULL, new_file_entries INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS scheduler_state(
 id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL DEFAULT 0, needs_sync INTEGER NOT NULL DEFAULT 1,
 failures INTEGER NOT NULL DEFAULT 0, retry_at TEXT, defer_since TEXT, alarm_at TEXT, last_result TEXT, last_finished TEXT);
INSERT OR IGNORE INTO scheduler_state(id) VALUES(1);
CREATE TABLE IF NOT EXISTS deadline_notices(
 assignment_pk INTEGER NOT NULL REFERENCES assignments, due TEXT NOT NULL, tier TEXT NOT NULL,
 observed_at TEXT NOT NULL, PRIMARY KEY(assignment_pk,due,tier));
CREATE TABLE IF NOT EXISTS telegram_account(
 id INTEGER PRIMARY KEY CHECK(id=1),owner INTEGER NOT NULL,bot INTEGER NOT NULL,
 offset INTEGER NOT NULL DEFAULT 0,history_seq INTEGER NOT NULL DEFAULT 0,poll_seconds INTEGER);
CREATE TABLE IF NOT EXISTS telegram_outbox(
 event TEXT PRIMARY KEY,body TEXT NOT NULL,sent INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS telegram_reviews(
 id INTEGER PRIMARY KEY,assignment_pk INTEGER NOT NULL REFERENCES assignments,
 version INTEGER NOT NULL, digest TEXT NOT NULL,path TEXT NOT NULL,token TEXT NOT NULL UNIQUE,
 state TEXT NOT NULL DEFAULT 'pending',message_id INTEGER,remind_at INTEGER NOT NULL DEFAULT 0,
 UNIQUE(assignment_pk,version));
CREATE TABLE IF NOT EXISTS telegram_actions(
 callback_id TEXT PRIMARY KEY,review_id INTEGER NOT NULL REFERENCES telegram_reviews,
 owner INTEGER NOT NULL,action TEXT NOT NULL,at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS telegram_notes(
 id INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, ref TEXT NOT NULL,
 acked INTEGER NOT NULL DEFAULT 0, snooze_until INTEGER, snoozes INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS telegram_listener(
 id INTEGER PRIMARY KEY CHECK(id=1), pid INTEGER, birth REAL, beat REAL);
CREATE TABLE IF NOT EXISTS telegram_transport(
 source TEXT PRIMARY KEY, bot INTEGER NOT NULL, birth REAL,
 observed REAL NOT NULL, outcome TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS calendar_account(
 id INTEGER PRIMARY KEY CHECK(id=1), status TEXT NOT NULL DEFAULT 'not_configured', detail TEXT NOT NULL DEFAULT '',
 calendar_id TEXT, authorized_at REAL, last_ok REAL, notified TEXT NOT NULL DEFAULT '', reconciled_run INTEGER);
INSERT OR IGNORE INTO calendar_account(id) VALUES(1);
CREATE TABLE IF NOT EXISTS calendar_prefs(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS calendar_items(
 item_key TEXT PRIMARY KEY, event_id TEXT NOT NULL, state TEXT NOT NULL, fingerprint TEXT NOT NULL,
 start_at TEXT NOT NULL, end_at TEXT NOT NULL, title TEXT NOT NULL, alarm_state TEXT NOT NULL DEFAULT 'none',
 alarm_fp TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '', updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS calendar_jobs(
 id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '', chat INTEGER, message_id INTEGER,
 state TEXT NOT NULL, pid INTEGER, birth REAL, created REAL NOT NULL, started REAL, finished REAL,
 progress TEXT NOT NULL DEFAULT '', result TEXT);
CREATE TABLE IF NOT EXISTS calendar_job_retry(
 job_id INTEGER PRIMARY KEY REFERENCES calendar_jobs(id) ON DELETE CASCADE,
 run_id INTEGER REFERENCES sync_runs(id), attempts INTEGER NOT NULL DEFAULT 0,
 retry_at REAL NOT NULL DEFAULT 0, exhausted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS calendar_view(
 id INTEGER PRIMARY KEY CHECK(id=1), chat INTEGER, message_id INTEGER, spec TEXT NOT NULL DEFAULT '',
 digest TEXT NOT NULL DEFAULT '', edited REAL NOT NULL DEFAULT 0, notice TEXT NOT NULL DEFAULT '');
INSERT OR IGNORE INTO calendar_view(id) VALUES(1);
CREATE TABLE IF NOT EXISTS telegram_updates(update_id INTEGER PRIMARY KEY,processed INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS telegram_file_checks(review_id INTEGER PRIMARY KEY REFERENCES telegram_reviews,stamp TEXT);
CREATE TABLE IF NOT EXISTS ai_briefs(assignment_pk INTEGER PRIMARY KEY REFERENCES assignments,
 run_id INTEGER NOT NULL REFERENCES sync_runs, attachments TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ai_jobs(id INTEGER PRIMARY KEY, assignment_pk INTEGER NOT NULL REFERENCES assignments,
 fingerprint TEXT UNIQUE NOT NULL, run_id INTEGER NOT NULL REFERENCES sync_runs, started TEXT NOT NULL,
 month TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, state TEXT NOT NULL,
 reserved_nusd INTEGER NOT NULL, charged_nusd INTEGER, input_tokens INTEGER, output_tokens INTEGER,
 result TEXT);
CREATE TABLE IF NOT EXISTS generated_documents(
 job_id INTEGER PRIMARY KEY REFERENCES ai_jobs, original TEXT NOT NULL, original_sha TEXT NOT NULL,
 validated TEXT, validated_sha TEXT, status TEXT NOT NULL, report TEXT NOT NULL,
 review_id INTEGER UNIQUE REFERENCES telegram_reviews);
CREATE TABLE IF NOT EXISTS classroom_views(
 class_id TEXT, session_id TEXT, run_id INTEGER NOT NULL REFERENCES sync_runs, url TEXT NOT NULL,
 PRIMARY KEY(class_id,session_id), FOREIGN KEY(class_id,session_id) REFERENCES sessions);
CREATE TABLE IF NOT EXISTS study_resources(
 class_id TEXT, session_id TEXT, resource_id TEXT, kind TEXT NOT NULL, title TEXT NOT NULL,
 progress TEXT NOT NULL, due TEXT,
 PRIMARY KEY(class_id,session_id,resource_id),
 FOREIGN KEY(class_id,session_id) REFERENCES classroom_views);
CREATE TABLE IF NOT EXISTS study_resource_availability(
 class_id TEXT, session_id TEXT, resource_id TEXT, state TEXT NOT NULL, observed_at TEXT NOT NULL,
 PRIMARY KEY(class_id,session_id,resource_id),
 FOREIGN KEY(class_id,session_id,resource_id) REFERENCES study_resources ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS study_checks(
 class_id TEXT, session_id TEXT, resource_id TEXT, checked_at TEXT NOT NULL,
 PRIMARY KEY(class_id,session_id,resource_id),
 FOREIGN KEY(class_id,session_id,resource_id) REFERENCES study_resources ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS study_batch(
 id INTEGER PRIMARY KEY CHECK(id=1), automatic INTEGER NOT NULL DEFAULT 0,
 state TEXT NOT NULL DEFAULT 'Idle', current_title TEXT NOT NULL DEFAULT '',
 detail TEXT NOT NULL DEFAULT '', pid INTEGER, birth REAL);
INSERT OR IGNORE INTO study_batch(id) VALUES(1);
CREATE TABLE IF NOT EXISTS study_worker_claim(id INTEGER PRIMARY KEY CHECK(id=1), token TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS study_events(
 id INTEGER PRIMARY KEY CHECK(id=1),
 pause_seq INTEGER NOT NULL DEFAULT 0, pause_kind TEXT NOT NULL DEFAULT '', pause_at REAL NOT NULL DEFAULT 0,
 ready_seq INTEGER NOT NULL DEFAULT 0, ready_at REAL NOT NULL DEFAULT 0,
 tg_pause INTEGER NOT NULL DEFAULT 0, tg_ready INTEGER NOT NULL DEFAULT 0,
 snd_pause INTEGER NOT NULL DEFAULT 0, snd_ready INTEGER NOT NULL DEFAULT 0,
 quiet INTEGER NOT NULL DEFAULT 0);
INSERT OR IGNORE INTO study_events(id) VALUES(1);
CREATE TABLE IF NOT EXISTS study_dashboard(
 id INTEGER PRIMARY KEY CHECK(id=1), chat INTEGER, message_id INTEGER,
 digest TEXT NOT NULL DEFAULT '', coarse TEXT NOT NULL DEFAULT '', edited REAL NOT NULL DEFAULT 0);
INSERT OR IGNORE INTO study_dashboard(id) VALUES(1);
CREATE TABLE IF NOT EXISTS study_batch_errors(reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS study_lengths(
 class_id TEXT,session_id TEXT,resource_id TEXT,seconds INTEGER,
 PRIMARY KEY(class_id,session_id,resource_id));
CREATE TABLE IF NOT EXISTS study_stage(
 id INTEGER PRIMARY KEY CHECK(id=1),course TEXT DEFAULT '',stage TEXT DEFAULT '',
 started REAL,duration REAL,scope TEXT DEFAULT 'all');
INSERT OR IGNORE INTO study_stage(id) VALUES(1);
CREATE TABLE IF NOT EXISTS study_inventory_check(id INTEGER PRIMARY KEY CHECK(id=1),run_id INTEGER,finished REAL);
CREATE TABLE IF NOT EXISTS study_item_times(class_id TEXT,session_id TEXT,resource_id TEXT,elapsed REAL,
 PRIMARY KEY(class_id,session_id,resource_id));
CREATE TABLE IF NOT EXISTS study_render_receipts(
 class_id TEXT,session_id TEXT,resource_id TEXT,version TEXT NOT NULL,
 PRIMARY KEY(class_id,session_id,resource_id));
CREATE TABLE IF NOT EXISTS study_recordings(
 class_id TEXT,session_id TEXT,resource_id TEXT,url TEXT NOT NULL,
 PRIMARY KEY(class_id,session_id,resource_id));
CREATE TABLE IF NOT EXISTS study_batch_items(
 class_id TEXT, session_id TEXT, resource_id TEXT, title TEXT, kind TEXT,
 outcome TEXT DEFAULT 'pending', failure TEXT DEFAULT '',
 PRIMARY KEY(class_id,session_id,resource_id));
CREATE TABLE IF NOT EXISTS study_inbox(
 class_id TEXT, session_id TEXT, resource_id TEXT, PRIMARY KEY(class_id,session_id,resource_id));
CREATE TABLE IF NOT EXISTS assignment_views(
 assignment_pk INTEGER PRIMARY KEY REFERENCES assignments, run_id INTEGER NOT NULL REFERENCES sync_runs,
 direct_url TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS submission_files(
 review_id INTEGER PRIMARY KEY REFERENCES telegram_reviews, owner INTEGER NOT NULL, source TEXT NOT NULL,
 archived TEXT NOT NULL, original_sha TEXT NOT NULL, name TEXT NOT NULL, due TEXT NOT NULL,
 brief_sha TEXT NOT NULL, validation TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'review',
 run_id INTEGER REFERENCES sync_runs, reason TEXT);
CREATE TABLE IF NOT EXISTS submission_attempts(
 assignment_pk INTEGER PRIMARY KEY REFERENCES assignments, review_id INTEGER NOT NULL UNIQUE REFERENCES submission_files,
 kind TEXT NOT NULL, state TEXT NOT NULL, started INTEGER NOT NULL, direct_url TEXT NOT NULL,
 receipt TEXT, message_id INTEGER);
CREATE TABLE IF NOT EXISTS retention_pins(digest TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS semester_completion(period_id TEXT PRIMARY KEY REFERENCES periods, confirmed INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS cleanup_log(id INTEGER PRIMARY KEY,at INTEGER NOT NULL,path TEXT NOT NULL,reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS obsolete_jobs(job_id INTEGER PRIMARY KEY REFERENCES ai_jobs,since INTEGER NOT NULL);
CREATE TRIGGER IF NOT EXISTS track_obsolete AFTER UPDATE OF state ON ai_jobs WHEN new.state<>old.state BEGIN
 DELETE FROM obsolete_jobs WHERE job_id=new.id;
 INSERT INTO obsolete_jobs SELECT new.id,unixepoch() WHERE new.state='superseded';
END;
"""


@contextmanager
def database(path=DATA / "database" / "academic.sqlite3"):
    path = Path(path)
    guarded(path.parent.parent, path.parent.name, path.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=10)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.row_factory = sqlite3.Row
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > 3:
            raise ValueError("The academic database requires a newer application.")
        db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nPRAGMA user_version=3;\nCOMMIT;")
        with db:
            db.execute("""INSERT OR IGNORE INTO session_availability(class_id,session_id,state,end_at,observed_at)
                SELECT class_id,id,'Unknown',NULL,last_seen FROM sessions""")
            db.execute("""INSERT OR IGNORE INTO session_schedule(class_id,session_id,status)
                SELECT class_id,id,'Unverified' FROM sessions""")
            db.execute("""INSERT OR IGNORE INTO study_resource_availability(
                class_id,session_id,resource_id,state,observed_at)
                SELECT r.class_id,r.session_id,r.resource_id,'Unknown',coalesce(b.observed_at,s.last_seen)
                FROM study_resources r JOIN sessions s ON (s.class_id,s.id)=(r.class_id,r.session_id)
                LEFT JOIN classroom_views v USING(class_id,session_id)
                LEFT JOIN sync_runs b ON b.id=v.run_id""")
        yield db


def store_snapshot(db, report):
    if report["issues"]:
        raise ValueError("Partial discovery cannot replace verified academic state.")
    at = report["observed_at"]
    with db:
        # Capture the last verified state from installations predating overdue tracking.
        overdue_sql = """INSERT OR IGNORE INTO overdue_observations
            SELECT pk,due,last_seen FROM assignments WHERE status IN ('overdue','not_started','in_progress')
            AND julianday(last_seen)>=julianday(due)"""
        db.execute(overdue_sql)
        for c in report["classes"]:
            db.execute("DELETE FROM semester_completion WHERE period_id=?", (c["period_id"],))
            db.execute("""INSERT INTO periods VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET
                       code=excluded.code,title=excluded.title""", (c["period_id"], c["period_code"], report["period"]))
            db.execute("""INSERT INTO courses VALUES(?,?,?) ON CONFLICT(period_id,code)
                       DO UPDATE SET title=excluded.title""", (c["period_id"], c["course_code"], c["title"]))
            db.execute("""INSERT INTO classes VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                       period_id=excluded.period_id, course_code=excluded.course_code, lms_course_id=excluded.lms_course_id,
                       component=excluded.component, section=excluded.section, source_url=excluded.source_url,
                       last_seen=excluded.last_seen""", (c["class_id"], c["period_id"], c["course_code"],
                       c["course_id"], c["component"], c["section"], c["url"], at))
            db.executemany("""INSERT INTO sessions VALUES(?,?,?,?,?) ON CONFLICT(class_id,id) DO UPDATE SET
                           number=excluded.number,end_raw=excluded.end_raw,last_seen=excluded.last_seen""",
                           [(c["class_id"], s["id"], s["number"], s["end_raw"], at) for s in c["sessions"]])
            db.executemany("""INSERT INTO session_availability(class_id,session_id,state,end_at,observed_at)
                VALUES(?,?,'Unknown',?,?) ON CONFLICT(class_id,session_id) DO UPDATE SET
                state='Unknown',end_at=excluded.end_at,observed_at=excluded.observed_at""",
                [(c["class_id"],s["id"],s.get("end_at"),at) for s in c["sessions"]])
            db.executemany("""INSERT INTO session_schedule(class_id,session_id,status)
                VALUES(?,?,'Unverified') ON CONFLICT(class_id,session_id) DO UPDATE SET status='Unverified'""",
                [(c["class_id"],s["id"]) for s in c["sessions"]])
        for a in report["obligations"]:
            db.execute("""INSERT INTO assignments(class_id,lms_id,session_id,title,category,mode,starts,due,
                       raw_status,status,restricted,source_url,last_seen,instructions) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(class_id,lms_id,session_key) DO UPDATE SET title=excluded.title,
                       category=excluded.category,mode=excluded.mode,starts=excluded.starts,due=excluded.due,
                       raw_status=excluded.raw_status,status=excluded.status,restricted=excluded.restricted,
                       source_url=excluded.source_url,last_seen=excluded.last_seen,
                       instructions=coalesce(excluded.instructions,assignments.instructions)""",
                       (a["class_id"], a["id"], a["session_id"], a["title"], a["category"], a["mode"],
                        a["start"], a["due"], a["raw_status"], a["status"], a["restricted"],
                        a["assessment_list_url"], at, a.get("instructions")))
        db.execute(overdue_sql + " AND last_seen=?", (at,))
        return db.execute("INSERT INTO sync_runs(observed_at) VALUES(?)", (at,)).lastrowid
