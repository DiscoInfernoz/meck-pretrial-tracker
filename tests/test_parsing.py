import unittest
from datetime import date, datetime, timezone

from app import collector as c
from app.metrics import bond_for, classify


class ParsingTests(unittest.TestCase):
    def test_parse_dotnet(self):
        self.assertEqual(c.parse_dotnet("/Date(1757562550000)/"),
                         datetime(2025, 9, 11, 3, 49, 10, tzinfo=timezone.utc))
        self.assertEqual(c.parse_dotnet("/Date(1757562550000-0400)/"),
                         datetime(2025, 9, 11, 3, 49, 10, tzinfo=timezone.utc))
        for empty in (None, "", "garbage", "/Date(0)/", "/Date(-62135578800000)/"):
            self.assertIsNone(c.parse_dotnet(empty), empty)

    def test_iso_is_utc_minutes(self):
        dt = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        self.assertEqual(c.iso(dt), "2026-01-02T03:04+00:00")
        self.assertIsNone(c.iso(None))

    def test_parse_mdy(self):
        self.assertEqual(c.parse_mdy(" 12/01/2026 "), date(2026, 12, 1))
        for bad in (None, "", "2026-12-01", "13/01/2026"):
            self.assertIsNone(c.parse_mdy(bad))

    def test_age_on_uses_local_birthday(self):
        # 1990-06-15 02:00 UTC is still June 14 in Charlotte.
        dob = datetime(1990, 6, 15, 2, tzinfo=timezone.utc)
        self.assertEqual(c.age_on(dob, date(2026, 6, 14)), 36)
        self.assertEqual(c.age_on(dob, date(2026, 6, 13)), 35)
        self.assertIsNone(c.age_on(None, date(2026, 1, 1)))

    def test_money(self):
        self.assertEqual(c.money("$50,000.00"), 50000.0)
        self.assertEqual(c.money(250), 250.0)
        for bad in (None, "", "N/A"):
            self.assertIsNone(c.money(bad))

    def test_clean(self):
        self.assertEqual(c.clean("  SEC "), "SEC")
        self.assertIsNone(c.clean("   "))
        self.assertIsNone(c.clean(None))

    def test_unique_arrests(self):
        rows = [{"ArrestNumber": "A1", "PID": 1}, {"ArrestNumber": "A1", "PID": 1},
                {"ArrestNumber": "", "PID": 2}, {"ArrestNumber": None, "PID": 3},
                {"ArrestNumber": "A2", "PID": None}, {"ArrestNumber": " A3 ", "PID": 4}]
        self.assertEqual(list(c.unique_arrests(rows)), ["A1", "A3"])


def ch(desc, cls, bond=None):
    return {"description": desc, "charge_class": cls, "bond_type": bond}


class ClassifyTests(unittest.TestCase):
    def test_violent_felony_needs_felony_class(self):
        self.assertEqual(classify([ch("AWDW SERIOUS INJURY", "FELONY - CLASS E")]),
                         "Violent felony")
        self.assertEqual(classify([ch("SIMPLE ASSAULT", "MISDEMEANOR")]), "Misdemeanor")
        self.assertEqual(classify([ch("ROBBERY WITH DANGEROUS WEAPON", "felony - class d")]),
                         "Violent felony")

    def test_any_violent_felony_wins(self):
        self.assertEqual(classify([ch("LARCENY", "FELONY - CLASS H"),
                                   ch("ATTEMPTED MURDER", "FELONY - CLASS B1"),
                                   ch("SPEEDING", "TRAFFIC")]), "Violent felony")

    def test_other_categories(self):
        self.assertEqual(classify([ch("POSSESS STOLEN GOODS", "FELONY - CLASS H")]),
                         "Other felony")
        self.assertEqual(classify([ch("DWLR", "TRAFFIC")]), "Traffic & infraction")
        self.assertEqual(classify([ch("LITTERING", "INFRACTION")]), "Traffic & infraction")
        self.assertEqual(classify([ch("ORDER FOR ARREST", None)]), "Order / process only")
        self.assertEqual(classify([]), "Order / process only")

    def test_bond_for_picks_most_restrictive(self):
        self.assertEqual(bond_for([ch("a", "", "UNS"), ch("b", "", "SEC")]), "Secured")
        self.assertEqual(bond_for([ch("a", "", "SEC"), ch("b", "", "NONE")]), "No bond allowed")
        self.assertEqual(bond_for([ch("a", "", "wpa")]), "Written promise")
        self.assertEqual(bond_for([ch("a", "", "CONSOL"), ch("b", "", None)]), "None listed")


if __name__ == "__main__":
    unittest.main()
