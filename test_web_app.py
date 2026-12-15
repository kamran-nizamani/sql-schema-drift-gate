"""Exercise the browser API with real user-supplied SQLite files over HTTP."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from make_demo import create_fixtures
from web_app import HOST, LocalServer, MAX_FILE_BYTES


def month_fixture(path, zone):
    rows = (("2026-11-15T12:00:00+00:00", 5000),
            ("2026-11-30T20:00:00+00:00", 12000),
            ("2026-12-10T12:00:00+00:00", 7000))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE reporting_sales(month TEXT, usd_cents INTEGER)")
        db.executemany("INSERT INTO reporting_sales VALUES (?, ?)", [
            (datetime.fromisoformat(ts).astimezone(zone).strftime("%Y-%m"), cents)
            for ts, cents in rows
        ])
        return db.execute("SELECT COUNT(*), SUM(usd_cents) FROM reporting_sales").fetchone()


class BrowserAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name) / "fixtures"
        create_fixtures(cls.root)
        cls.server = LocalServer(0)
        cls.addClassCleanup(cls.server.server_close)
        cls.thread = Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.thread.join, 3)
        cls.addClassCleanup(cls.server.shutdown)

    def request(self, method, path, data=None, headers=None):
        with closing(HTTPConnection(HOST, self.server.server_port, timeout=3)) as conn:
            conn.request(method, path, body=data, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.headers, response.read()

    def post(self, before, after, report="monthly-revenue", **overrides):
        left = before if isinstance(before, bytes) else (self.root / f"{before}.sqlite3").read_bytes()
        right = after if isinstance(after, bytes) else (self.root / f"{after}.sqlite3").read_bytes()
        headers = {"Origin": self.server.origin, "Content-Type": "application/octet-stream",
                   "X-Drift-Request": "1", "X-Drift-Before-Bytes": str(len(left)),
                   "X-Drift-Report": report}
        headers.update(overrides)
        status, response_headers, data = self.request("POST", "/compare", left + right, headers)
        return status, response_headers, json.loads(data)

    def test_serves_app_and_prevents_caching_and_framing(self):
        code, headers, body = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertIn(b'Compare snapshots', body)
        self.assertEqual(self.request("GET", "/app.js")[0], 200)
        self.assertEqual(self.request("GET", "/app.css")[0], 200)
        self.assertEqual(self.request("GET", "/schema_drift.py")[0], 404)
        self.assertEqual(self.request("GET", "/", headers={"Host": "unrelated.invalid"})[0], 403)

    def test_real_files_produce_correct_drift_and_unchanged_without_editing_sources(self):
        prior = (self.root / "before.sqlite3").read_bytes()
        code, headers, data = self.post("before", "fanout")
        self.assertEqual((code, data["status"], headers["Cache-Control"]), (200, "drift", "no-store"))
        self.assertEqual(data["changed"], [{
            "key": [["text", "2026-11"]],
            "fields": {"revenue_cents": {"before": ["integer", "17000"], "after": ["integer", "29000"]}}
        }])
        self.assertEqual(self.post("before", "index")[2]["status"], "unchanged")
        self.assertEqual((self.root / "before.sqlite3").read_bytes(), prior)

    def test_new_missing_and_typed_difference(self):
        code, _, data = self.post("before", "changed", "orders-by-id")
        self.assertEqual((code, data["status"]), (200, "drift"))
        self.assertEqual(tuple(len(data[k]) for k in ("changed", "missing", "new")), (1, 1, 1))
        self.assertEqual(data["changed"][0]["fields"]["usd_cents"]["after"][0], "real")

    def test_equal_grand_total_does_not_mask_month_boundary_change(self):
        left, right = self.root / "karachi", self.root / "utc"
        self.assertEqual(month_fixture(left, timezone(timedelta(hours=5))), (3, 24000))
        self.assertEqual(month_fixture(right, timezone.utc), (3, 24000))
        code, _, data = self.post(left.read_bytes(), right.read_bytes())
        self.assertEqual((code, data["status"]), (200, "drift"))
        self.assertEqual([(row["key"][0][1], row["fields"]["revenue_cents"]["before"][1],
                           row["fields"]["revenue_cents"]["after"][1]) for row in data["changed"]],
                         [("2026-11", "5000", "17000"), ("2026-12", "19000", "7000")])

    def test_untrusted_origin_and_cross_site_forms_fail_closed(self):
        self.assertEqual(self.post("before", "before", Origin="http://unrelated.invalid")[0], 403)
        self.assertEqual(self.post("before", "before", **{"X-Drift-Request": "0"})[0], 403)
        self.assertEqual(self.post("before", "before", **{"Host": "unrelated.invalid"})[0], 403)
        self.assertEqual(self.post("before", "before", **{"Content-Type": "text/plain"})[0], 415)

    def test_rejects_non_allowlisted_report(self):
        self.assertEqual(self.post("before", "before", "unknown")[2]["code"], "invalid_report")

    def test_rejects_invalid_and_wal_snapshots(self):
        code, _, data = self.post(b"bad snapshot" * 3, "before")
        self.assertEqual((code, data["code"]), (422, "invalid_snapshot"))
        self.assertNotIn(self.tmp.name, data["message"])
        source = (self.root / "before.sqlite3").read_bytes()
        wal = source[:18] + b"\x02\x02" + source[20:]
        self.assertEqual(self.post("before", wal)[2]["code"], "wal_snapshot")

    def test_rejects_files_exceeding_size_before_body_read(self):
        headers = {"Origin": self.server.origin, "Content-Type": "application/octet-stream",
                   "X-Drift-Request": "1", "X-Drift-Before-Bytes": str(MAX_FILE_BYTES + 1),
                   "X-Drift-Report": "monthly-revenue", "Content-Length": str(MAX_FILE_BYTES + 21)}
        code, _, data = self.request("POST", "/compare", b"", headers)
        self.assertEqual((code, json.loads(data)["code"]), (413, "upload_limit"))

    def test_caps_result_bytes_before_comparison(self):
        with patch("web_app.MAX_REPORT_BYTES", 10):
            code, _, data = self.post("before", "before")
        self.assertEqual((code, data["code"]), (422, "result_byte_limit"))

    def test_missing_schema_duplicate_key_and_null_key_have_distinct_errors(self):
        for invalid, report, expected in (("missing-view", "monthly-revenue", "query_failed"),
                                          ("duplicate", "orders-by-id", "duplicate_key"),
                                          ("null-key", "orders-by-id", "null_key")):
            with self.subTest(expected=expected):
                code, _, data = self.post("before", invalid, report)
                self.assertEqual((code, data["code"]), (422, expected))


if __name__ == "__main__":
    unittest.main()
