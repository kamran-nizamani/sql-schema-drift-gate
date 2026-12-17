"""Regression test for grouping drift in the existing browser API."""
from contextlib import closing
import sqlite3
import unittest

from test_web_app import BrowserAPI


def fixture(path, nocase):
    with closing(sqlite3.connect(path)) as db, db:
        ddl = (
            "CREATE TABLE reporting_sales(month TEXT COLLATE NOCASE, usd_cents INTEGER)"
            if nocase else "CREATE TABLE reporting_sales(month TEXT COLLATE BINARY, usd_cents INTEGER)"
        )
        db.execute(ddl)
        db.executemany("INSERT INTO reporting_sales VALUES (?,?)",
                       [("2026-12UTC", 5000), ("2026-12utc", 7000)])
        return db.execute("SELECT COUNT(*),SUM(usd_cents) FROM reporting_sales").fetchone()


class CollationSnapshot(BrowserAPI):
    def test_collation_drift_with_identical_input_rows(self):
        left = self.root / "binary.sqlite3"
        right = self.root / "nocase.sqlite3"
        self.assertEqual(fixture(left, False), (2, 12000))
        self.assertEqual(fixture(right, True), (2, 12000))
        for case in ("binary", "nocase"):
            self.assertEqual(self.post(case, case)[2]["status"], "unchanged")
        status, _, report = self.post("binary", "nocase")
        self.assertEqual((status, report["status"], len(report["changed"]),
                          len(report["missing"]), report["new"]),
                         (200, "drift", 1, 1, []))
        changed = report["changed"][0]
        missing = report["missing"][0]
        key = changed["key"][0][1]
        self.assertIn(key, ("2026-12UTC", "2026-12utc"))
        self.assertEqual({key, missing["key"][0][1]}, {"2026-12UTC", "2026-12utc"})
        self.assertEqual(changed["fields"]["revenue_cents"]["after"], ["integer", "12000"])
        self.assertEqual(sum(int(i) for i in [
            changed["fields"]["revenue_cents"]["before"][1],
            missing["row"]["revenue_cents"][1],
        ]), 12000)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([CollationSnapshot("test_collation_drift_with_identical_input_rows")])
