import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import db

# The schema as the MVP created it, before schema_version existed.
LEGACY_SCHEMA = """
CREATE TABLE stays (jid TEXT PRIMARY KEY, pid INTEGER NOT NULL, arrest_num TEXT,
    committed_at TEXT, released_at TEXT, status TEXT, age INTEGER,
    is_active INTEGER NOT NULL DEFAULT 0, fetched_at TEXT NOT NULL);
CREATE INDEX stays_pid ON stays(pid);
CREATE INDEX stays_arrest ON stays(arrest_num);
CREATE TABLE arrests (arrest_num TEXT PRIMARY KEY, pid INTEGER NOT NULL,
    arrest_date TEXT NOT NULL, agency TEXT, fetched_at TEXT NOT NULL);
CREATE INDEX arrests_date ON arrests(arrest_date);
CREATE INDEX arrests_pid ON arrests(pid);
CREATE TABLE charges (arrest_num TEXT NOT NULL, seq INTEGER NOT NULL, description TEXT,
    charge_class TEXT, bond_type TEXT, bond_amount REAL, process TEXT, case_number TEXT,
    magistrate TEXT, PRIMARY KEY (arrest_num, seq));
CREATE TABLE collected_days (day TEXT PRIMARY KEY, arrests INTEGER NOT NULL,
    collected_at TEXT NOT NULL);
CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL,
    finished_at TEXT, days TEXT, requests INTEGER, error TEXT);
"""


def columns(conn, table):
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "t.db"
        real = db.connect
        self.conns = []

        def tracked(*a, **k):
            conn = real(*a, **k)
            self.conns.append(conn)
            return conn
        patcher = mock.patch.object(db, "connect", tracked)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        for conn in self.conns:
            conn.close()
        self.tmp.cleanup()

    def test_fresh_database_gets_latest_schema(self):
        conn = db.connect(self.path)
        self.assertEqual(db.schema_version(conn), db.SCHEMA_VERSION)
        self.assertIn("errors", columns(conn, "collected_days"))
        self.assertIn("seen_at", columns(conn, "stays"))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM people").fetchone()[0], 0)
        versions = [r[0] for r in conn.execute("SELECT version FROM schema_version")]
        self.assertEqual(versions, [v for v, _, _ in db.MIGRATIONS])

    def test_legacy_database_upgrades_and_keeps_data(self):
        legacy = sqlite3.connect(self.path)
        legacy.executescript(LEGACY_SCHEMA)
        legacy.executemany("INSERT INTO stays VALUES (?,?,?,?,?,?,?,?,?)", [
            ("J1", 7, "A1", "2026-01-01T10:00+00:00", "2026-01-01T12:00+00:00", "R", 30, 0,
             "2026-01-05T00:00:00+00:00"),
            ("J2", 7, "A2", "2026-02-01T10:00+00:00", None, "IN", 30, 1,
             "2026-02-03T00:00:00+00:00"),
            ("J3", 8, "A3", "2026-02-01T10:00+00:00", None, "IN", 40, 1,
             "2026-02-02T00:00:00+00:00"),
        ])
        legacy.execute("INSERT INTO collected_days VALUES ('2026-02-01', 3, 'x')")
        legacy.execute("INSERT INTO runs (started_at) VALUES ('x')")
        legacy.commit()
        legacy.close()

        conn = db.connect(self.path)
        self.assertEqual(db.schema_version(conn), db.SCHEMA_VERSION)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM stays").fetchone()[0], 3)
        self.assertEqual(dict(conn.execute("SELECT * FROM collected_days").fetchone()),
                         {"day": "2026-02-01", "arrests": 3, "collected_at": "x", "errors": 0})
        people = {r["pid"]: dict(r) for r in conn.execute("SELECT * FROM people")}
        self.assertEqual(people[7]["stays_fetched_at"], "2026-02-03T00:00:00+00:00")
        self.assertEqual(people[7]["stays_listed"], 2)
        self.assertEqual(people[8]["stays_listed"], 1)
        seen = conn.execute("SELECT COUNT(*) FROM stays WHERE seen_at = fetched_at").fetchone()[0]
        self.assertEqual(seen, 3)

    def test_migrate_is_idempotent(self):
        conn = db.connect(self.path)
        conn.close()
        conn = db.connect(self.path)
        self.assertEqual(db.migrate(conn), db.SCHEMA_VERSION)
        n = conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0]
        self.assertEqual(n, len(db.MIGRATIONS))

    def test_stepwise_upgrade(self):
        conn = db.connect(self.path, migrate_schema=False)
        self.assertEqual(db.migrate(conn, target=1), 1)
        self.assertNotIn("errors", columns(conn, "collected_days"))
        self.assertEqual(db.migrate(conn), db.SCHEMA_VERSION)
        self.assertIn("errors", columns(conn, "collected_days"))

    def test_failed_migration_rolls_back_completely(self):
        def bad(conn):
            conn.execute("CREATE TABLE half_done (x)")
            conn.execute("ALTER TABLE stays ADD COLUMN half INTEGER")
            raise RuntimeError("boom")

        conn = db.connect(self.path)
        with mock.patch.object(db, "MIGRATIONS", db.MIGRATIONS + [(99, "bad", bad)]), \
                mock.patch.object(db, "SCHEMA_VERSION", 99):
            with self.assertRaises(RuntimeError):
                db.migrate(conn)
        self.assertEqual(db.schema_version(conn), db.SCHEMA_VERSION)
        self.assertNotIn("half", columns(conn, "stays"))
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        self.assertNotIn("half_done", tables)

    def test_newer_database_is_refused(self):
        conn = db.connect(self.path)
        conn.execute("INSERT INTO schema_version VALUES (999, 'x', 'from the future')")
        conn.commit()
        with self.assertRaises(RuntimeError):
            db.migrate(conn)


if __name__ == "__main__":
    unittest.main()
