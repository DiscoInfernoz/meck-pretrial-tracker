"""SQLite storage.

Privacy by design: no names, addresses, dates of birth or mugshots are stored.
The sheriff's PID is kept server-side only so records can be refreshed; it is
never sent to the browser. Public views use an HMAC-derived anonymous ID.
"""
import hashlib
import hmac
import os
import secrets
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parent.parent / "data"))

# ---------- schema & migrations ----------
#
# Each migration is (version, description, function). They run in order, each
# in its own transaction, and the highest applied version is recorded in
# `schema_version`. Never edit a migration that has shipped; add a new one.
# Migration 1 is the original MVP schema and uses IF NOT EXISTS, so databases
# created before versioning existed upgrade cleanly.

def _m1_baseline(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS stays (
        jid           TEXT PRIMARY KEY,     -- jail ID, one per booking
        pid           INTEGER NOT NULL,     -- sheriff person ID (internal only)
        arrest_num    TEXT,
        committed_at  TEXT,                 -- UTC ISO-8601 booking time
        released_at   TEXT,                 -- UTC ISO-8601 release time, NULL if in custody
        status        TEXT,                 -- imprisonment status text
        age           INTEGER,              -- age at booking (DOB itself is not stored)
        is_active     INTEGER NOT NULL DEFAULT 0,
        fetched_at    TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS stays_pid ON stays(pid);
    CREATE INDEX IF NOT EXISTS stays_arrest ON stays(arrest_num);

    CREATE TABLE IF NOT EXISTS arrests (
        arrest_num    TEXT PRIMARY KEY,
        pid           INTEGER NOT NULL,
        arrest_date   TEXT NOT NULL,        -- local (America/New_York) date, YYYY-MM-DD
        agency        TEXT,
        fetched_at    TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS arrests_date ON arrests(arrest_date);
    CREATE INDEX IF NOT EXISTS arrests_pid ON arrests(pid);

    CREATE TABLE IF NOT EXISTS charges (
        arrest_num    TEXT NOT NULL,
        seq           INTEGER NOT NULL,
        description   TEXT,
        charge_class  TEXT,                 -- raw ArrestType, e.g. 'FELONY - CLASS F'
        bond_type     TEXT,                 -- SEC, UNS, CASH, CUST, NONE, CONSOL, ...
        bond_amount   REAL,
        process       TEXT,
        case_number   TEXT,
        magistrate    TEXT,
        PRIMARY KEY (arrest_num, seq)
    );

    CREATE TABLE IF NOT EXISTS collected_days (
        day           TEXT PRIMARY KEY,     -- YYYY-MM-DD
        arrests       INTEGER NOT NULL,
        collected_at  TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS runs (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at    TEXT NOT NULL,
        finished_at   TEXT,
        days          TEXT,
        requests      INTEGER,
        error         TEXT
    );
    """)


def _m2_crawl_state(conn):
    """Checkpoints for long, interruptible crawls."""
    conn.executescript("""
    -- One row per person whose full stay history has been fetched. The
    -- Inmate search returns all stays in the 3-year window, so a person
    -- fetched after day D needn't be fetched again for an arrest on day D.
    CREATE TABLE people (
        pid               INTEGER PRIMARY KEY,
        stays_fetched_at  TEXT,             -- UTC time of the last full stay-list fetch
        stays_listed      INTEGER           -- stays the sheriff listed at that time
    );

    -- Per-item failures (after retries) so a day can be marked done without
    -- losing track of what is missing.
    CREATE TABLE crawl_errors (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id     INTEGER,
        at         TEXT NOT NULL,
        day        TEXT,
        kind       TEXT NOT NULL,           -- 'arrest', 'person', 'stay', 'day'
        item       TEXT,                    -- arrest number / jid (never a name)
        error      TEXT
    );
    CREATE INDEX crawl_errors_day ON crawl_errors(day);
    """)
    conn.execute("ALTER TABLE collected_days ADD COLUMN errors INTEGER NOT NULL DEFAULT 0")
    conn.execute("ALTER TABLE runs ADD COLUMN kind TEXT")
    conn.execute("ALTER TABLE runs ADD COLUMN stop_reason TEXT")
    # When the person's stay list last included this stay. An open stay that
    # disappears from a later list was probably expunged or re-keyed.
    conn.execute("ALTER TABLE stays ADD COLUMN seen_at TEXT")
    conn.execute("UPDATE stays SET seen_at = fetched_at")
    # Seed checkpoints from existing data. MAX(fetched_at) is a lower bound on
    # the last full fetch (closed stays aren't rewritten), so it is safe: at
    # worst a person is fetched once more than needed.
    conn.execute("""
        INSERT INTO people (pid, stays_fetched_at, stays_listed)
        SELECT pid, MAX(fetched_at), COUNT(*) FROM stays GROUP BY pid
    """)


MIGRATIONS = [
    (1, "baseline MVP schema", _m1_baseline),
    (2, "crawl checkpoints: people, crawl_errors, run/day bookkeeping", _m2_crawl_state),
]
SCHEMA_VERSION = MIGRATIONS[-1][0]


def schema_version(conn) -> int:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version ("
                 "version INTEGER NOT NULL, applied_at TEXT NOT NULL, description TEXT)")
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    return row[0] or 0


def migrate(conn, target: int = None) -> int:
    """Apply pending migrations up to `target` (default: latest). Returns the
    resulting version."""
    target = SCHEMA_VERSION if target is None else target
    current = schema_version(conn)
    conn.commit()
    if current > SCHEMA_VERSION:
        raise RuntimeError(f"database schema v{current} is newer than this code "
                           f"(v{SCHEMA_VERSION}); upgrade the app")
    for version, desc, fn in MIGRATIONS:
        if version <= current or version > target:
            continue
        # executescript() would commit implicitly, so migrations run through
        # _Recorder (statement by statement) inside one explicit transaction.
        old = conn.isolation_level
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Another process may have migrated while we waited for the lock.
            applied = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
            if (applied or 0) >= version:
                conn.execute("COMMIT")
                current = version
                continue
            fn(_Recorder(conn))
            conn.execute("INSERT INTO schema_version VALUES (?, ?, ?)",
                         (version, _now(), desc))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.isolation_level = old
        current = version
    return current


class _Recorder:
    """Runs a migration function, turning executescript() into individual
    execute() calls so the whole migration stays inside one transaction."""

    def __init__(self, conn):
        self.conn = conn

    def executescript(self, script):
        for stmt in _statements(script):
            self.conn.execute(stmt)

    def execute(self, *args):
        return self.conn.execute(*args)


def _statements(script):
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                yield buf.strip()
            buf = ""
    if buf.strip():
        yield buf.strip()


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db_path() -> Path:
    return DATA_DIR / "tracker.db"


def connect(path=None, migrate_schema: bool = True) -> sqlite3.Connection:
    if path is None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        path = db_path()
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    if migrate_schema:
        migrate(conn)
    return conn


def _salt() -> bytes:
    """Secret salt so anonymous IDs can't be reversed by hashing every PID."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = DATA_DIR / "anon_salt"
    if not path.exists():
        path.write_text(secrets.token_hex(32))
        path.chmod(0o600)
    return bytes.fromhex(path.read_text().strip())


_SALT = None


def anon_id(pid: int) -> str:
    global _SALT
    if _SALT is None:
        _SALT = _salt()
    digest = hmac.new(_SALT, str(pid).encode(), hashlib.sha256).hexdigest()
    return f"P-{digest[:6].upper()}"
