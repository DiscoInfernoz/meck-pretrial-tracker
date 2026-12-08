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
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parent.parent / "data"))

SCHEMA = """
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
"""


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATA_DIR / "tracker.db", timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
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
