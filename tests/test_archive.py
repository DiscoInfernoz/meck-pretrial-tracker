"""Archive tests with a fake Sheriff site. All records are synthetic."""
import csv
import re
import importlib
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock


def dotnet(dt):
    return f"/Date({int(dt.timestamp() * 1000)})/" if dt else None


class FakeClient:
    """Stands in for archiver.Client: answers api() and fetch() from dicts."""

    def __init__(self):
        self.requests = 0
        self.arrests = {}     # 'MM/DD/YYYY' -> rows
        self.charges = {}
        self.stays = {}       # pid -> rows
        self.summaries = {}
        self.fail = set()     # arrest numbers / pids whose calls raise
        self.down = False

    def api(self, path, **p):
        self.requests += 1
        if self.down:
            raise ConnectionError("site down")
        if path == "/Arrest/_Search":
            rows = self.arrests.get(p["arrestDate"], [])
            return [dict(r, TotalRows=len(rows)) for r in rows]
        if p.get("arrestNum") in self.fail or str(p.get("pid")) in self.fail:
            raise ConnectionError("boom")
        if path == "/Arrest/_Details":
            return {"Name": "SYNTHETIC PERSON", "Address": "1 FAKE ST"}
        if path == "/Arrest/_Charges":
            return self.charges.get(p["arrestNum"], [])
        if path == "/Inmate/_Search":
            return self.stays.get(int(p["pid"]), [])
        if path == "/Inmate/_Summary":
            return self.summaries[p["jid"]]
        return []  # charges by OBID, sentences

    def fetch(self, url, accept_json=True, tries=4):
        self.requests += 1
        return b"\xff\xd8fakejpeg", "image/jpeg"


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        env = mock.patch.dict(os.environ, {"ARCHIVE_DIR": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        from archive import archiver, export, store
        self.store = importlib.reload(store)
        self.archiver = importlib.reload(archiver)
        self.export = importlib.reload(export)
        self.conn = self.store.connect()
        self.client = FakeClient()
        self.today = self.archiver.today_local()
        self.day = self.today - timedelta(days=10)
        self.add_world()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def add_arrest(self, num, pid, charges, day=None):
        day = day or self.day
        self.client.arrests.setdefault(day.strftime("%m/%d/%Y"), []).append({
            "ArrestNumber": num, "PID": pid, "ArrestedDate": day.strftime("%m/%d/%Y"),
            "FirstName": "SYNTHETIC", "LastName": "PERSON",
            "DOB": dotnet(datetime(1990, 1, 1, 12, tzinfo=timezone.utc)), "Race": "X", "Sex": "M",
            "ImageUrl": f"https://example.invalid/{num}.jpg"})
        self.client.charges[num] = charges

    def add_stay(self, pid, jid, num, booked, released=None):
        self.client.stays.setdefault(pid, []).append(
            {"JID": jid, "ArrestNumber": num, "IsActive": "N" if released else "Y"})
        self.client.summaries[jid] = {"Committed": dotnet(booked), "Released": dotnet(released),
                                      "ImprisonmentStatus": "STATE INMATE"}

    def add_world(self):
        d = datetime(self.day.year, self.day.month, self.day.day, 15, tzinfo=timezone.utc)
        self.add_arrest("A1", 1, [{"Description": "AWDW SERIOUS INJURY",
                                   "ArrestType": "FELONY", "BondType": "SEC",
                                   "BondAmount": "50,000.00", "SequenceNum": 1}])
        self.add_stay(1, "J1", "A1", d, d + timedelta(hours=10))
        self.add_stay(1, "J0", "A0", d - timedelta(days=20), d - timedelta(days=12))
        self.add_arrest("A2", 2, [{"Description": "ASSAULT ON A FEMALE", "ArrestType": None,
                                   "BondType": "CONSOL", "SequenceNum": 1}])
        self.add_stay(2, "J2", "A2", d)
        self.add_arrest("A3", 3, [{"Description": "SPEEDING", "ArrestType": "TRAFFIC",
                                   "BondType": "NONE", "BondAmount": "0", "SequenceNum": 1}])

    def days_done(self):
        return [r[0] for r in self.conn.execute("SELECT day FROM days")]


class ArchiveDayTests(ArchiveTest):
    def test_one_failing_item_does_not_block_the_day(self):
        self.client.fail.add("A2")
        self.archiver.archive_day(self.conn, self.client, self.day)
        self.assertEqual(self.days_done(), [self.day.isoformat()])
        failed = [tuple(r) for r in self.conn.execute("SELECT kind, item FROM failed_items")]
        self.assertEqual(failed, [("arrest", "A2")])
        # Fixed later: the nightly retry fills it in and clears the log.
        self.client.fail.clear()
        self.archiver.retry_failed_days(self.conn, self.client)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM failed_items").fetchone()[0], 0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM arrests WHERE arrest_num='A2'").fetchone()[0], 1)

    def test_mostly_failing_day_is_not_marked_done(self):
        self.client.fail.update({"A1", "A2", "A3", "1", "2"})
        with self.assertRaises(self.archiver.DayFailed):
            self.archiver.archive_day(self.conn, self.client, self.day)
        self.assertEqual(self.days_done(), [])
        self.assertEqual(self.archiver.next_backfill_day(self.conn), self.today - timedelta(days=1))

    def test_site_down_search_fails_and_day_is_not_marked(self):
        self.client.down = True
        with self.assertRaises(ConnectionError):
            self.archiver.archive_day(self.conn, self.client, self.day)
        self.assertEqual(self.days_done(), [])


class VerifyTests(ArchiveTest):
    def setUp(self):
        super().setUp()
        self.archiver.archive_day(self.conn, self.client, self.day)

    def count(self):
        return self.conn.execute("SELECT COUNT(*) FROM arrests").fetchone()[0]

    def test_single_expunction_is_purged(self):
        key = self.day.strftime("%m/%d/%Y")
        self.client.arrests[key] = [r for r in self.client.arrests[key] if r["ArrestNumber"] != "A3"]
        # 1 of 3 missing is over the 25% default; allow it for this small fixture.
        with mock.patch.object(self.archiver, "VERIFY_MAX_MISSING", 0.5):
            self.assertEqual(self.archiver.verify_day(self.conn, self.client, self.day), 1)
        self.assertEqual(self.count(), 2)
        self.assertEqual(self.conn.execute("SELECT reason FROM removals").fetchone()[0],
                         "expunged_or_removed")

    def test_empty_search_deletes_nothing(self):
        self.client.arrests.clear()
        self.assertEqual(self.archiver.verify_day(self.conn, self.client, self.day), 0)
        self.assertEqual(self.count(), 3)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM removals").fetchone()[0], 0)
        photos = list(Path(self.tmp.name, "photos").rglob("*.jpg"))
        self.assertEqual(len(photos), 3)

    def test_mass_disappearance_deletes_nothing(self):
        key = self.day.strftime("%m/%d/%Y")
        self.client.arrests[key] = self.client.arrests[key][:1]
        self.assertEqual(self.archiver.verify_day(self.conn, self.client, self.day), 0)
        self.assertEqual(self.count(), 3)


class ExportTests(ArchiveTest):
    def setUp(self):
        super().setUp()
        self.archiver.archive_day(self.conn, self.client, self.day)
        self.out = Path(self.tmp.name) / "exports"
        self.counts = self.export.export(self.out, conn=self.conn)

    def read(self, name):
        with open(self.out / name, encoding="utf-8-sig") as fh:
            return list(csv.DictReader(fh))

    def test_files_and_counts(self):
        self.assertEqual(self.counts, {"arrests.csv": 3, "charges.csv": 3, "stays.csv": 3})
        self.assertTrue((self.out / "DATA_DICTIONARY.md").exists())
        self.assertFalse(any(p.name.startswith(".") for p in Path(self.tmp.name).iterdir()))

    def test_no_personal_or_lookup_identifiers(self):
        text = "".join((self.out / n).read_text(encoding="utf-8-sig")
                       for n in ("arrests.csv", "charges.csv", "stays.csv"))
        for secret in ("SYNTHETIC", "PERSON", "FAKE ST", "1990-01-01", "A1", "J1",
                       "example.invalid"):
            self.assertNotRegex(text, rf"(?<![\w-]){re.escape(secret)}(?![\w-])")

    def test_derived_columns(self):
        rows = {r["category"]: r for r in self.read("arrests.csv")}
        violent = rows["Violent felony"]
        self.assertEqual(violent["hours_to_release"], "10.0")
        self.assertEqual(violent["released_within_24h"], "1")
        self.assertEqual(violent["prior_bookings_3yr"], "1")
        self.assertEqual(violent["booked_within_30d_of_release"], "1")
        self.assertEqual(violent["total_bond"], "50000.0")
        self.assertEqual(violent["bond"], "Secured")
        self.assertTrue(violent["age"].isdigit())
        # The unclassed assault lands in 'Order / process only' and is flagged.
        unclassed = rows["Order / process only"]
        self.assertEqual(unclassed["unclassed_charges"], "1")
        self.assertEqual(unclassed["in_custody"], "1")
        self.assertEqual(unclassed["released_at"], "")
        traffic = rows["Traffic & infraction"]
        self.assertEqual((traffic["booked"], traffic["hours_to_release"]), ("0", ""))

    def test_ids_join_and_stay_stable(self):
        arrests = self.read("arrests.csv")
        charges = self.read("charges.csv")
        self.assertEqual({r["arrest_id"] for r in arrests}, {r["arrest_id"] for r in charges})
        first = sorted(r["person_id"] for r in arrests)
        self.export.export(self.out, conn=self.conn)
        self.assertEqual(sorted(r["person_id"] for r in self.read("arrests.csv")), first)
        stays = self.read("stays.csv")
        self.assertEqual(len({r["person_id"] for r in stays} & set(first)), 2)


if __name__ == "__main__":
    unittest.main()
