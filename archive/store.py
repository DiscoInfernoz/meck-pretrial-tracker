"""SQLite storage for the private arrest archive.

Every record keeps the sheriff's full JSON response in a raw_json column, so
nothing on the page is lost even if a field isn't broken out into a column.
Photos are saved as files under DATA_DIR/photos and indexed in `photos`.
"""
import os
import sqlite3
from pathlib import Path

DATA_DIR = Path(os.environ.get("ARCHIVE_DIR", Path(__file__).resolve().parent.parent / "archive-data"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS people (
    pid            INTEGER PRIMARY KEY,   -- fingerprint-based person ID
    first_name     TEXT, middle_name TEXT, last_name TEXT, full_name TEXT, alias TEXT,
    dob            TEXT,                  -- YYYY-MM-DD
    race           TEXT, ethnicity TEXT, sex TEXT,
    height         TEXT, weight TEXT,
    address        TEXT, address2 TEXT,
    first_seen     TEXT NOT NULL,
    last_seen      TEXT NOT NULL,
    history_fetched_at TEXT               -- last time all jail stays were pulled
);

CREATE TABLE IF NOT EXISTS arrests (
    arrest_num     TEXT PRIMARY KEY,
    pid            INTEGER NOT NULL,
    arrest_date    TEXT NOT NULL,         -- YYYY-MM-DD (local)
    arrested_time  TEXT, arrested_by TEXT,
    first_name     TEXT, middle_name TEXT, last_name TEXT, full_name TEXT, alias TEXT,
    dob            TEXT, race TEXT, ethnicity TEXT, sex TEXT,
    height_feet    TEXT, height_inches TEXT, weight TEXT, address TEXT,
    image_url      TEXT, mugshot_url TEXT,
    search_json    TEXT,                  -- raw row from the arrest search
    details_json   TEXT,                  -- raw arrest details response
    first_seen     TEXT NOT NULL,
    last_seen      TEXT NOT NULL          -- last time it appeared in a date search
);
CREATE INDEX IF NOT EXISTS arrests_pid ON arrests(pid);
CREATE INDEX IF NOT EXISTS arrests_date ON arrests(arrest_date);
CREATE INDEX IF NOT EXISTS arrests_name ON arrests(last_name, first_name);

CREATE TABLE IF NOT EXISTS arrest_charges (
    arrest_num     TEXT NOT NULL,
    seq            INTEGER NOT NULL,
    description    TEXT, arrest_type TEXT, process TEXT,
    bond_type      TEXT, bond_amount TEXT,
    case_number    TEXT, magistrate_initials TEXT, record_id TEXT,
    raw_json       TEXT,
    PRIMARY KEY (arrest_num, seq)
);

CREATE TABLE IF NOT EXISTS stays (
    jid            TEXT PRIMARY KEY,      -- jail ID, one per booking
    pid            INTEGER NOT NULL,
    arrest_num     TEXT,
    obid           TEXT,
    committed_at   TEXT,                  -- UTC ISO-8601
    released_at    TEXT,                  -- UTC ISO-8601, NULL while in custody
    is_active      INTEGER NOT NULL DEFAULT 0,
    imprisonment_status TEXT, housing TEXT, by_field TEXT,
    full_name      TEXT, alias TEXT, address TEXT, address2 TEXT,
    raw_json       TEXT,                  -- raw summary response
    search_json    TEXT,                  -- raw row from the inmate search
    fetched_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS stays_pid ON stays(pid);
CREATE INDEX IF NOT EXISTS stays_arrest ON stays(arrest_num);

CREATE TABLE IF NOT EXISTS stay_charges (
    jid            TEXT NOT NULL,
    idx            INTEGER NOT NULL,
    reference      TEXT, offense_code TEXT, description TEXT,
    disp           TEXT, actual_bail_amount TEXT,
    county         TEXT, court TEXT, court_date TEXT, case_number TEXT,
    order_type     TEXT, ofa TEXT,
    raw_json       TEXT,
    PRIMARY KEY (jid, idx)
);

CREATE TABLE IF NOT EXISTS stay_sentences (
    jid            TEXT NOT NULL,
    idx            INTEGER NOT NULL,
    start_date     TEXT, end_date TEXT, end_date2 TEXT,
    raw_json       TEXT,
    PRIMARY KEY (jid, idx)
);

CREATE TABLE IF NOT EXISTS photos (
    arrest_num     TEXT PRIMARY KEY,
    pid            INTEGER NOT NULL,
    path           TEXT NOT NULL,         -- relative to DATA_DIR
    sha256         TEXT NOT NULL,
    bytes          INTEGER NOT NULL,
    content_type   TEXT,
    source_url     TEXT,
    fetched_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS days (
    day            TEXT PRIMARY KEY,      -- YYYY-MM-DD
    arrests        INTEGER NOT NULL,
    collected_at   TEXT NOT NULL,
    verified_at    TEXT
);

CREATE TABLE IF NOT EXISTS removals (          -- no personal data kept here
    arrest_num     TEXT NOT NULL,
    arrest_date    TEXT,
    reason         TEXT NOT NULL,         -- 'expunged_or_removed' or 'aged_out'
    detected_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS failed_items (     -- items that failed after retries
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    day            TEXT NOT NULL,         -- arrest date the item belongs to
    kind           TEXT NOT NULL,         -- 'arrest' or 'person'
    item           TEXT NOT NULL,         -- arrest number or pid
    error          TEXT,
    at             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    kind           TEXT NOT NULL,
    started_at     TEXT NOT NULL,
    finished_at    TEXT,
    days_done      INTEGER DEFAULT 0,
    requests       INTEGER DEFAULT 0,
    error          TEXT
);
"""


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATA_DIR / "archive.db", timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    return conn
