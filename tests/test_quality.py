import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from app import collector as c
from app import db, quality
from tests.fake_sheriff import world
from tests.test_collector import make_client, today_local

NOW = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)


class QualityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "q.db")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def stay(self, jid, pid, arrest, committed, released=None, active=None, age=30,
             seen="2026-12-01T00:00:00+00:00"):
        active = (released is None) if active is None else active
        self.conn.execute(
            "INSERT INTO stays (jid, pid, arrest_num, committed_at, released_at, status, age, "
            "is_active, fetched_at, seen_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (jid, pid, arrest, committed, released, "S", age, int(active), seen, seen))

    def results(self):
        self.conn.commit()
        return {r["name"]: r for r in quality.checks(self.conn, long_days=730, now=NOW)}

    def test_clean_collection_has_no_errors(self):
        fake, days = world(today_local())
        c.run(days, refresh=False, conn=self.conn, client=make_client(fake), lock=False)
        res = quality.checks(self.conn)
        errors = [r["name"] for r in res if r["severity"] == "error" and r["count"]]
        self.assertEqual(errors, [])
        by = {r["name"]: r for r in res}
        # A-3 was a citation with no booking.
        self.assertEqual(by["arrest_without_stay"]["count"], 1)
        self.assertEqual(by["arrest_without_stay"]["examples"][0]["arrest_num"], "A-3")
        self.assertEqual(by["duplicate_bookings"]["count"], 0)

    def test_detects_problems(self):
        t = "2026-06-01T10:00+00:00"
        self.stay("J1", 1, "A1", t, "2026-05-31T10:00+00:00")             # release < booking
        self.stay("J2", 2, "A2", t, "2026-06-02T10:00+00:00")
        self.stay("J3", 2, "A3", t, "2026-06-02T11:00+00:00")             # duplicate booking
        self.stay("J4", 3, "A4", "2021-01-01T00:00+00:00", "2025-01-01T00:00+00:00")  # 4 years
        self.stay("J5", 4, "A5", "2023-01-01T00:00+00:00")                 # open > 730 days
        self.stay("J6", 5, "A6", t, None, active=False)                    # inactive, no release
        self.stay("J7", 6, "A7", "2027-06-01T00:00+00:00")                 # future
        self.stay("J8", 7, "A8", t, age=4)                                 # implausible age
        self.stay("J9", 8, "A9", t, seen="2026-06-02T00:00:00+00:00")      # vanished
        self.conn.execute("INSERT INTO people VALUES (8, '2026-07-01T00:00:00+00:00', 0)")
        self.conn.execute("INSERT INTO arrests VALUES ('A2', 99, '2026-06-01', NULL, 'x')")
        self.conn.execute("INSERT INTO collected_days VALUES ('2026-06-01', 0, 'x', 2)")
        r = self.results()
        self.assertEqual(r["release_before_booking"]["count"], 1)
        self.assertEqual(r["release_before_booking"]["examples"][0]["jid"], "J1")
        self.assertEqual(r["duplicate_bookings"]["count"], 1)
        self.assertEqual(r["duplicate_bookings"]["examples"][0]["jids"].split(","), ["J2", "J3"])
        self.assertEqual(r["long_closed_stays"]["count"], 1)
        self.assertEqual(r["long_open_stays"]["count"], 1)
        self.assertEqual(r["inactive_without_release"]["count"], 1)
        self.assertEqual(r["future_timestamps"]["count"], 1)
        self.assertEqual(r["implausible_age"]["count"], 1)
        self.assertEqual(r["open_stay_vanished"]["count"], 1)
        self.assertEqual(r["arrest_pid_mismatch"]["count"], 1)
        self.assertEqual(r["arrest_without_charges"]["count"], 1)
        self.assertEqual(r["days_with_zero_arrests"]["count"], 1)
        self.assertEqual(r["days_with_errors"]["count"], 1)
        text = quality.format_checks(list(r.values()))
        self.assertIn("[ERR] release_before_booking", text)

    def test_personal_data_column_is_flagged(self):
        self.assertEqual(self.results()["personal_data_columns"]["count"], 0)
        self.conn.execute("ALTER TABLE stays ADD COLUMN last_name TEXT")
        r = self.results()["personal_data_columns"]
        self.assertEqual(r["count"], 1)
        self.assertEqual(r["examples"][0], {"table": "stays", "column": "last_name"})

    def test_status(self):
        fake, days = world(today_local())
        c.run(days, refresh=False, conn=self.conn, client=make_client(fake), lock=False)
        s = quality.status(self.conn)
        self.assertEqual(s["days"]["collected"], 3)
        self.assertEqual(s["days"]["earliest"], days[0].isoformat())
        self.assertEqual(s["days"]["gaps_between"], 0)
        self.assertEqual(s["records"]["arrests"], 5)
        self.assertEqual(s["records"]["stays"], 5)
        self.assertEqual(s["records"]["open_stays"], 1)
        self.assertEqual(s["records"]["people"], 4)
        self.assertEqual(s["runs"][0]["stop_reason"], "completed")
        self.assertIn("3-year window", quality.format_status(s))

    def test_status_gaps(self):
        for d in ("2026-12-01", "2026-12-04"):
            self.conn.execute("INSERT INTO collected_days VALUES (?, 5, 'x', 0)", (d,))
        s = quality.status(self.conn, today=date(2026, 12, 8))
        self.assertEqual(s["days"]["gaps_between"], 2)
        self.assertEqual(s["days"]["in_window"], 2)


if __name__ == "__main__":
    unittest.main()
