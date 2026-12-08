import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from app import collector as c
from app import db
from tests.fake_sheriff import FakeSheriff, charge, world


def today_local():
    return datetime.now(c.LOCAL_TZ).date()


def make_client(fake, **budget):
    return c.Client(delay=0, budget=c.Budget(**budget), opener=fake, sleep=lambda s: None)


def snapshot(conn):
    """Collected content, without timestamps that differ between runs."""
    return {
        "arrests": sorted(map(tuple, conn.execute(
            "SELECT arrest_num, pid, arrest_date FROM arrests"))),
        "charges": sorted(map(tuple, conn.execute(
            "SELECT arrest_num, seq, description, charge_class, bond_type, bond_amount "
            "FROM charges"))),
        "stays": sorted(map(tuple, conn.execute(
            "SELECT jid, pid, arrest_num, committed_at, released_at, status, age, is_active "
            "FROM stays"))),
        "days": sorted(map(tuple, conn.execute("SELECT day, arrests, errors FROM collected_days"))),
        "people": sorted(r[0] for r in conn.execute(
            "SELECT pid FROM people WHERE stays_fetched_at IS NOT NULL")),
    }


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conns = []

    def tearDown(self):
        for conn in self.conns:
            conn.close()
        self.tmp.cleanup()

    def conn(self):
        conn = db.connect(Path(self.tmp.name) / f"t{len(self.conns)}.db")
        self.conns.append(conn)
        return conn


class ClientTests(unittest.TestCase):
    def test_retries_server_errors_then_succeeds(self):
        fake = FakeSheriff()
        fake.charges["A"] = [charge("X", "MISDEMEANOR")]
        fake.fail[("/Arrest/_Charges", "A")] = [c.HttpError(503), ConnectionResetError()]
        slept = []
        client = c.Client(delay=0, opener=fake, sleep=slept.append)
        self.assertEqual(client.get("/Arrest/_Charges", {"arrestNum": "A"})[0]["Description"], "X")
        self.assertEqual(client.requests, 3)
        self.assertEqual(len(slept), 2)
        self.assertLess(slept[0], slept[1])  # exponential backoff
        self.assertEqual(client.consecutive_failures, 0)

    def test_html_error_page_is_retried(self):
        calls = []

        def opener(url, headers, timeout):
            calls.append(url)
            return b"<html>busy</html>" if len(calls) == 1 else b"[]"
        client = c.Client(delay=0, opener=opener, sleep=lambda s: None)
        self.assertEqual(client.get("/x", {}), [])
        self.assertEqual(len(calls), 2)

    def test_client_errors_are_not_retried(self):
        fake = FakeSheriff()
        client = c.Client(delay=0, opener=fake, sleep=lambda s: None)
        with self.assertRaises(c.HttpError):
            client.get("/Arrest/_Charges", {"arrestNum": "missing"})
        self.assertEqual(client.requests, 1)
        self.assertEqual(client.failures, 1)

    def test_retry_after_is_honoured(self):
        fake = FakeSheriff()
        err = c.HttpError(429)
        err.retry_after = "30"
        fake.fail[("/Arrest/_Charges", "A")] = [err]
        fake.charges["A"] = []
        slept = []
        c.Client(delay=0, opener=fake, sleep=slept.append).get("/Arrest/_Charges",
                                                               {"arrestNum": "A"})
        self.assertGreaterEqual(slept[0], 30)

    def test_rate_limit_delay_between_requests(self):
        fake = FakeSheriff()
        slept = []
        client = c.Client(delay=5, opener=fake, sleep=slept.append)
        client.get("/Arrest/_Search", {"arrestDate": "01/01/2026"})
        client.get("/Arrest/_Search", {"arrestDate": "01/02/2026"})
        self.assertEqual(len(slept), 1)
        self.assertGreater(slept[0], 4)

    def test_consecutive_failures_abort(self):
        fake = FakeSheriff()
        client = c.Client(delay=0, attempts=1, opener=fake, sleep=lambda s: None)
        for _ in range(c.MAX_CONSECUTIVE_FAILURES - 1):
            with self.assertRaises(c.HttpError):
                client.get("/nope", {})
        with self.assertRaises(c.TooManyFailures):
            client.get("/nope", {})

    def test_budgets(self):
        fake = FakeSheriff()
        client = make_client(fake, max_requests=2)
        client.get("/Arrest/_Search", {"arrestDate": "x"})
        client.get("/Arrest/_Search", {"arrestDate": "x"})
        with self.assertRaises(c.StopCrawl) as cm:
            client.get("/Arrest/_Search", {"arrestDate": "x"})
        self.assertEqual(cm.exception.reason, "max_requests")
        self.assertEqual(len(fake.calls), 2)

        t = [0.0]
        budget = c.Budget(max_hours=1, clock=lambda: t[0])
        budget.check(0)
        t[0] = 3600
        with self.assertRaises(c.StopCrawl) as cm:
            budget.check(0)
        self.assertEqual(cm.exception.reason, "max_hours")

        budget = c.Budget()
        budget.stop_requested = "signal"
        with self.assertRaises(c.StopCrawl):
            budget.check(0)


class CollectTests(Base):
    def test_full_run(self):
        fake, days = world(today_local())
        conn = self.conn()
        result = c.run(days, refresh=False, conn=conn, client=make_client(fake), lock=False)
        self.assertEqual(result["stop_reason"], "completed")
        snap = snapshot(conn)
        self.assertEqual([a[0] for a in snap["arrests"]], ["A-1", "A-2", "A-3", "A-4", "A-5"])
        self.assertEqual(len(snap["charges"]), 6)
        self.assertEqual({s[0] for s in snap["stays"]}, {"J-0", "J-1", "J-2", "J-4", "J-5"})
        self.assertEqual([d[1] for d in snap["days"]], [2, 2, 1])
        stays = {r["jid"]: dict(r) for r in conn.execute("SELECT * FROM stays")}
        self.assertIsNone(stays["J-5"]["released_at"])
        self.assertEqual(stays["J-5"]["is_active"], 1)
        self.assertEqual(stays["J-1"]["age"], 36 if days[0] >= date(days[0].year, 6, 15)
                         else 35)
        # Person 101 has arrests on d1 and d3 but their stay list is fetched once.
        self.assertEqual(fake.count("/Inmate/_Search"), 4)  # 101, 102, 103, 104
        self.assertEqual(result["people_skipped"], 1)
        # No personal data from the fixtures reached the database.
        dump = "\n".join(conn.iterdump())
        self.assertNotIn("SYNTHETIC", dump)
        self.assertNotIn("PERSON", dump)

    def test_rerun_is_nearly_free(self):
        fake, days = world(today_local())
        conn = self.conn()
        c.run(days, refresh=False, conn=conn, client=make_client(fake), lock=False)
        before = len(fake.calls)
        plan = c.plan_backfill(conn, today_local(), 12)
        self.assertEqual([d for d in plan if d in days], [])
        # Even forcing the same days again only repeats the three day searches.
        c.run(days, refresh=False, conn=conn, client=make_client(fake), lock=False)
        self.assertEqual([p for p, _ in fake.calls[before:]], ["/Arrest/_Search"] * 3)

    def test_interrupted_anywhere_resumes_to_same_result(self):
        fake, days = world(today_local())
        reference = self.conn()
        c.run(days, refresh=False, conn=reference, client=make_client(fake), lock=False)
        expected = snapshot(reference)
        total = len(fake.calls)

        for cut in range(1, total):
            fake, days = world(today_local())
            conn = self.conn()
            first = c.run(days, refresh=False, conn=conn,
                          client=make_client(fake, max_requests=cut), lock=False)
            self.assertEqual(first["stop_reason"], "max_requests", cut)
            todo = [d for d in c.plan_backfill(conn, today_local(), 12) if d in days]
            second = c.run(todo, refresh=False, conn=conn, client=make_client(fake), lock=False)
            self.assertEqual(second["stop_reason"], "completed")
            self.assertEqual(snapshot(conn), expected, f"cut after {cut} requests")
            # Resuming never costs more than starting over (+1 repeated day search).
            self.assertLessEqual(len(fake.calls), total + 1 + len(days), cut)
            conn.close()

    def test_keyboard_interrupt_is_recorded(self):
        fake, days = world(today_local())
        fake.fail[("/Inmate/_Search", "102")] = [KeyboardInterrupt()]
        conn = self.conn()
        result = c.run(days, refresh=False, conn=conn, client=make_client(fake), lock=False)
        self.assertEqual(result["stop_reason"], "interrupted")
        run = conn.execute("SELECT * FROM runs").fetchone()
        self.assertEqual(run["stop_reason"], "interrupted")
        self.assertIsNotNone(run["finished_at"])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM collected_days").fetchone()[0], 0)

    def test_item_errors_are_logged_and_retryable(self):
        fake, days = world(today_local())
        del fake.charges["A-2"]  # 404 for one arrest's charges
        conn = self.conn()
        result = c.run(days, refresh=False, conn=conn, client=make_client(fake), lock=False)
        self.assertEqual(result["stop_reason"], "completed")
        self.assertEqual(result["item_errors"], 1)
        err = conn.execute("SELECT * FROM crawl_errors").fetchone()
        self.assertEqual((err["kind"], err["item"], err["day"]),
                         ("arrest", "A-2", days[0].isoformat()))
        errs = dict(map(tuple, conn.execute("SELECT day, errors FROM collected_days")))
        self.assertEqual(errs[days[0].isoformat()], 1)
        self.assertNotIn(days[0], c.plan_backfill(conn, today_local(), 12))
        retry = [d for d in c.plan_backfill(conn, today_local(), 12, retry_errors=True)
                 if d in days]
        self.assertEqual(retry, [days[0]])
        fake.charges["A-2"] = [charge("LARCENY OF MOTOR VEHICLE", "FELONY - CLASS H")]
        c.run(retry, refresh=False, conn=conn, client=make_client(fake), lock=False)
        errs = dict(map(tuple, conn.execute("SELECT day, errors FROM collected_days")))
        self.assertEqual(errs[days[0].isoformat()], 0)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM arrests WHERE arrest_num='A-2'").fetchone()[0], 1)

    def test_failed_stay_leaves_person_unchecked(self):
        fake, days = world(today_local())
        fake.fail[("/Inmate/_Summary", "J-2")] = [c.HttpError(404)]
        conn = self.conn()
        c.run(days, refresh=False, conn=conn, client=make_client(fake), lock=False)
        self.assertNotIn(102, snapshot(conn)["people"])
        self.assertFalse(c.person_is_fresh(conn, 102, days[0]))

    def test_site_down_aborts_without_marking_days(self):
        fake, days = world(today_local())
        fake.fail[("/Arrest/_Search", "*")] = [c.HttpError(503)] * 100
        conn = self.conn()
        client = c.Client(delay=0, attempts=2, opener=fake, sleep=lambda s: None)
        with self.assertRaises(RuntimeError):
            # 3 days x 1 failure each isn't enough to trip the breaker, so use more days
            c.run(days + [days[-1] + timedelta(days=i) for i in (1, 2, 3)], refresh=False,
                  conn=conn, client=client, lock=False)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM collected_days").fetchone()[0], 0)
        run = conn.execute("SELECT * FROM runs").fetchone()
        self.assertEqual(run["stop_reason"], "error")
        self.assertIn("TooManyFailures", run["error"])
        self.assertEqual(client.requests, 2 * c.MAX_CONSECUTIVE_FAILURES)

    def test_person_paging(self):
        fake, days = world(today_local())
        fake.page_size = 2  # forces 2 pages for person 101's 3 stays
        conn = self.conn()
        client = make_client(fake)
        with mock.patch.object(c, "PAGE_SIZE", 2):
            c.run(days, refresh=False, conn=conn, client=client, lock=False)
        self.assertIn("J-0", {s[0] for s in snapshot(conn)["stays"]})

    def test_freshness_margin(self):
        conn = self.conn()
        conn.execute("INSERT INTO people VALUES (1, '2026-03-10T15:00:00+00:00', 1)")
        self.assertTrue(c.person_is_fresh(conn, 1, date(2026, 3, 8)))
        self.assertFalse(c.person_is_fresh(conn, 1, date(2026, 3, 9)))
        self.assertFalse(c.person_is_fresh(conn, 2, date(2020, 1, 1)))


class RefreshTests(Base):
    def setUp(self):
        super().setUp()
        self.fake, self.days = world(today_local())
        self.conn_ = self.conn()
        c.run(self.days, refresh=False, conn=self.conn_, client=make_client(self.fake),
              lock=False)
        # Pretend the last fetch was two days ago so refresh considers everyone.
        self.conn_.execute("UPDATE people SET stays_fetched_at='2000-01-01T00:00:00+00:00'")
        self.conn_.commit()

    def release_101(self):
        when = datetime.combine(self.days[-1], datetime.min.time(), timezone.utc) \
            + timedelta(days=3)
        self.fake.release(101, "J-5", when)
        return when

    def test_roster_refresh(self):
        when = self.release_101()
        crawl = c.Crawl(self.conn_, make_client(self.fake))
        before = len(self.fake.calls)
        c.refresh_active(crawl)
        paths = [p for p, _ in self.fake.calls[before:]]
        self.assertEqual(paths, ["/Inmate/_Search", "/Inmate/_Summary"])
        row = self.conn_.execute("SELECT * FROM stays WHERE jid='J-5'").fetchone()
        self.assertEqual(row["released_at"], c.iso(when))
        self.assertEqual(row["is_active"], 0)

    def test_still_in_custody_costs_one_request(self):
        crawl = c.Crawl(self.conn_, make_client(self.fake))
        before = len(self.fake.calls)
        c.refresh_active(crawl)
        self.assertEqual(len(self.fake.calls) - before, 1)
        self.assertIsNone(self.conn_.execute(
            "SELECT released_at FROM stays WHERE jid='J-5'").fetchone()[0])

    def test_incomplete_roster_falls_back_to_people(self):
        when = self.release_101()
        self.fake.roster_override = [{"JID": f"X-{i}", "PID": 900 + i, "IsActive": "Y"}
                                     for i in range(10)]
        self.fake.page_size = 5
        with mock.patch.object(c, "PAGE_SIZE", 5):
            # Serve only the first page: the roster claims 10 but we see 5.
            orig = self.fake.answer

            def answer(path, params):
                if params.get("activeOnly") == "true" and params.get("page") == "2":
                    return []
                return orig(path, params)
            self.fake.answer = answer
            c.refresh_active(c.Crawl(self.conn_, make_client(self.fake)))
        row = self.conn_.execute("SELECT * FROM stays WHERE jid='J-5'").fetchone()
        self.assertEqual(row["released_at"], c.iso(when))
        self.assertIn(("/Inmate/_Search", "101"),
                      [(p, q.get("pid")) for p, q in self.fake.calls])

    def test_recently_fetched_people_are_skipped(self):
        self.conn_.execute("UPDATE people SET stays_fetched_at=?", (c.now_iso(),))
        self.conn_.commit()
        before = len(self.fake.calls)
        c.refresh_active(c.Crawl(self.conn_, make_client(self.fake)))
        self.assertEqual(len(self.fake.calls), before)


class PlanTests(Base):
    def test_plan_backfill(self):
        conn = self.conn()
        today = date(2026, 12, 8)
        for d in ("2026-12-01", "2026-12-06", "2026-12-07"):
            conn.execute("INSERT INTO collected_days (day, arrests, collected_at, errors) "
                         "VALUES (?, 1, 'x', ?)", (d, 1 if d == "2026-12-01" else 0))
        plan = [d.isoformat() for d in c.plan_backfill(conn, today, 8)]
        # 12-01 done; 12-06 and 12-07 are recent, so always re-collected.
        self.assertEqual(plan, ["2026-11-30", "2026-12-02", "2026-12-03", "2026-12-04",
                                "2026-12-05", "2026-12-06", "2026-12-07"])
        newest = c.plan_backfill(conn, today, 8, order="newest", retry_errors=True)
        self.assertEqual(newest[0].isoformat(), "2026-12-07")
        self.assertIn(date(2026, 12, 1), newest)


class LockTests(unittest.TestCase):
    def test_second_collector_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(db, "DATA_DIR", Path(tmp)):
            with c.collector_lock():
                with self.assertRaises(c.CollectorBusy):
                    with c.collector_lock():
                        pass
            with c.collector_lock():  # released again
                pass


if __name__ == "__main__":
    unittest.main()
