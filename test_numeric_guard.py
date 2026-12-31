"""Regression coverage for indeterminate and non-finite report results."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from schema_drift import GateError, pg_reader

SCRIPT = Path(__file__).with_name("schema_drift.py")
class SQLiteNumericTests(unittest.TestCase):
    def gate(self, left, right, report="monthly-revenue", summary=False):
        with tempfile.TemporaryDirectory() as folder:
            paths = [Path(folder) / name for name in ("before.sqlite3", "after.sqlite3")]
            for path, rows in zip(paths, (left, right)):
                with closing(sqlite3.connect(path)) as db:
                    db.executescript("CREATE TABLE orders(id INTEGER, month TEXT, usd_cents); "
                                     "CREATE VIEW reporting_sales AS SELECT month, usd_cents FROM orders;")
                    db.executemany("INSERT INTO orders VALUES (?,?,?)", [(i, "2026-12", x) for i,x in enumerate(rows,1)])
                    db.commit()
            original = [p.read_bytes() for p in paths]
            r = subprocess.run([sys.executable, str(SCRIPT), "--before", str(paths[0]), "--after", str(paths[1]),
                                "--report", report, *(["--summary"] if summary else [])],
                               capture_output=True, text=True, timeout=10)
            self.assertEqual([p.read_bytes() for p in paths], original)
            return r

    def assert_gate_error(self, r, code, side):
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(r.stdout, "")
        out = json.loads(r.stderr)
        self.assertEqual(out["code"], code)
        self.assertTrue(out["message"].startswith(side + ":"))

    def test_distinct_overflowed_totals_cannot_false_pass(self):
        # IEEE floating SUMs overflow to the same infinity despite different inputs.
        for sign in (1,-1):
            with self.subTest(sign=sign):
                r = self.gate([sign*1e308, sign*1e308], [sign*1e308, sign*1.7e308], summary=True)
                self.assert_gate_error(r, "nonfinite_result", "before")

    def test_explicit_infinity_in_after_row_is_not_a_comparable_value(self):
        r = self.gate([42.0], [float("inf")], report="orders-by-id", summary=True)
        self.assert_gate_error(r, "nonfinite_result", "after")

    def test_indeterminate_monthly_sum_is_not_evidence_of_equality(self):
        # SQLite returns NULL for indeterminate opposite infinities. All-null
        # monthly totals are also not verifiable monetary totals.
        for left in ([float("inf"), float("-inf")], [None]):
            with self.subTest(left=left):
                self.assert_gate_error(self.gate(left, left), "indeterminate_total", "before")

    def test_monthly_sum_rejects_silent_sqlite_text_and_blob_coercion(self):
        # SUM silently treats invalid TEXT/BLOB as zero and parses numeric
        # strings; a migration can therefore report identical totals.
        for corrupt in ("SYNTHETIC_PRIVATE_MARKER", b"invalid", "1.5"):
            normal = 1.5 if corrupt == "1.5" else 0.0
            clean, invalid = [500.0, normal], [500.0, corrupt]
            for side, left, right in (("before", invalid, clean), ("after", clean, invalid)):
                for summary in (False, True):
                    with self.subTest(corrupt=corrupt, side=side, summary=summary):
                        r = self.gate(left, right, summary=summary)
                        self.assert_gate_error(r, "invalid_monetary_input", side)
                        self.assertNotIn("SYNTHETIC_PRIVATE_MARKER", r.stderr)

    def grouped_label_gate(self, declaration, left, right, *, summary=False, as_view=False):
        with tempfile.TemporaryDirectory() as folder:
            paths = [Path(folder) / name for name in ("before.sqlite3", "after.sqlite3")]
            for path, keys in zip(paths, (left, right)):
                with closing(sqlite3.connect(path)) as db:
                    table = "orders" if as_view else "reporting_sales"
                    db.execute(f"CREATE TABLE {table}(month {declaration}, usd_cents INTEGER)")
                    db.executemany(f"INSERT INTO {table} VALUES (?, 10)", [(key,) for key in keys])
                    if as_view:
                        db.execute("CREATE VIEW reporting_sales AS SELECT month, usd_cents FROM orders")
                    db.commit()
            original = [path.read_bytes() for path in paths]
            r = subprocess.run([sys.executable, str(SCRIPT), "--before", str(paths[0]),
                                "--after", str(paths[1]), "--report", "monthly-revenue",
                                *(["--summary"] if summary else [])],
                               text=True, capture_output=True, timeout=10)
            self.assertEqual([path.read_bytes() for path in paths], original)
            return r

    def test_monthly_group_cannot_hide_distinct_key_spellings_or_storage_types(self):
        # SQLite GROUP BY uses the declared collation and numeric equality.
        # A group may return an arbitrary representative with the same SUM
        # even though exact typed key identities differ within that group.
        for declaration, clean, ambiguous in (
                ("TEXT COLLATE NOCASE", ["PRIVATE_LABEL", "PRIVATE_LABEL"],
                 ["PRIVATE_LABEL", "private_label"]),
                ("TEXT COLLATE RTRIM", ["PRIVATE_LABEL", "PRIVATE_LABEL"],
                 ["PRIVATE_LABEL", "PRIVATE_LABEL "]),
                ("", [1, 1], [1, 1.0])):
            for side, left, right in (("before", ambiguous, clean), ("after", clean, ambiguous)):
                for summary in (False, True):
                    with self.subTest(declaration=declaration, side=side, summary=summary):
                        r = self.grouped_label_gate(declaration, left, right, summary=summary)
                        self.assert_gate_error(r, "ambiguous_group_key", side)
                        self.assertNotIn("PRIVATE_LABEL", r.stderr)
                        self.assertNotIn("private_label", r.stderr)
            # Agreement of two ambiguous grouped results is not proof either.
            with self.subTest(declaration=declaration, side="both"):
                self.assert_gate_error(self.grouped_label_gate(declaration, ambiguous, ambiguous),
                                       "ambiguous_group_key", "before")

    def preserves_real_affinity_zero_sign(self):
        # Older SQLite versions may normalize -0.0 to +0.0 on disk for
        # REAL affinity. Verify the representation actually read, rather
        # than demanding drift for a sign the source engine already lost.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "probe.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE probe(month REAL)")
                db.execute("INSERT INTO probe VALUES (?)", (-0.0,))
                db.commit()
            with closing(sqlite3.connect(path)) as db:
                value, kind = db.execute("SELECT month, typeof(month) FROM probe").fetchone()
                self.assertEqual(kind, "real")
                return value.hex() == "-0x0.0p+0"

    def test_monthly_group_rejects_mixed_signed_real_zero_keys(self):
        # SQLite numeric equality coalesces +0.0 and -0.0, even where
        # the closed snapshot preserves both representations as REAL.
        preserves_real = self.preserves_real_affinity_zero_sign()
        for declaration, as_view in (("", False), ("REAL", False), ("BLOB", False), ("", True), ("REAL", True)):
            preserved = declaration != "REAL" or preserves_real
            clean = [0.0, 0.0]
            ambiguous = [0.0, -0.0]
            for side, left, right in (("before", ambiguous, clean), ("after", clean, ambiguous)):
                for summary in (False, True):
                    with self.subTest(declaration=declaration, as_view=as_view, side=side, summary=summary):
                        r = self.grouped_label_gate(declaration, left, right, summary=summary, as_view=as_view)
                        if preserved:
                            self.assert_gate_error(r, "ambiguous_group_key", side)
                        else:
                            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            with self.subTest(declaration=declaration, as_view=as_view, side="both"):
                r = self.grouped_label_gate(declaration, ambiguous, ambiguous, as_view=as_view)
                if preserved:
                    self.assert_gate_error(r, "ambiguous_group_key", "before")
                else:
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_monthly_group_preserves_unambiguous_zero_key_types_and_signs(self):
        cases = (
            ("", [0.0, 0.0], [0.0, 0.0], 0),
            ("", [-0.0, -0.0], [-0.0, -0.0], 0),
            ("", [0.0, 0.0], [-0.0, -0.0], 1),
            ("REAL", [0.0, 0.0], [-0.0, -0.0], int(self.preserves_real_affinity_zero_sign())),
            ("", [0, 0], [0, 0], 0),
            ("TEXT", ["0", "0"], ["0", "0"], 0),
            ("BLOB", [b"0", b"0"], [b"0", b"0"], 0),
            ("", [-1.5, 1.5], [-1.5, 1.5], 0),
        )
        for declaration, left, right, expected in cases:
            with self.subTest(declaration=declaration, left=left, right=right):
                r = self.grouped_label_gate(declaration, left, right)
                self.assertEqual(r.returncode, expected, r.stdout + r.stderr)
                out = json.loads(r.stdout)
                self.assertEqual(out["status"], "unchanged" if expected == 0 else "drift")
                if expected == 1:
                    self.assertEqual(out["missing"][0]["key"], [["real", "0x0.0p+0"]])
                    self.assertEqual(out["new"][0]["key"], [["real", "-0x0.0p+0"]])

    def test_unambiguous_monthly_groups_preserve_existing_typed_keys_and_totals(self):
        cases = (
            ("TEXT COLLATE NOCASE", ["Jan", "Jan"], ["Jan", "Jan"], 0),
            ("TEXT COLLATE BINARY", ["Jan", "jan"], ["Jan", "Jan"], 1),
            ("", [1, 2.0], [1, 2.0], 0),
            ("", [1, 1], [1.0, 1.0], 1),
            ("NUMERIC", [1, 1.0], [1, 1], 0),
        )
        for declaration, left, right, expected in cases:
            with self.subTest(declaration=declaration, left=left, right=right):
                r = self.grouped_label_gate(declaration, left, right)
                self.assertEqual(r.returncode, expected, r.stdout + r.stderr)
                self.assertEqual(json.loads(r.stdout)["status"], "unchanged" if expected == 0 else "drift")

    def test_monthly_numeric_affinity_and_nullable_detail_controls(self):
        # NULL alongside a finite value is allowed by SQL SUM semantics.
        self.assertEqual(self.gate([500.0, None], [500.0, None]).returncode, 0)
        # Detail reports are typed comparisons, not monetary validation.
        self.assertEqual(self.gate(["1.5"], ["1.5"], report="orders-by-id").returncode, 0)
        self.assertEqual(self.gate([b"invalid"], [b"invalid"], report="orders-by-id").returncode, 0)
        # Actual SQLite numeric affinity can convert a numeric string to REAL.
        # Validate the stored type rather than the original Python input.
        with tempfile.TemporaryDirectory() as folder:
            paths = [Path(folder) / name for name in ("b.sqlite3", "a.sqlite3")]
            for path in paths:
                with closing(sqlite3.connect(path)) as db:
                    db.execute("CREATE TABLE reporting_sales(month TEXT, usd_cents REAL)")
                    db.execute("INSERT INTO reporting_sales VALUES (?,?)", ("2026-12", "1.5"))
                    self.assertEqual(db.execute("SELECT typeof(usd_cents) FROM reporting_sales").fetchone()[0], "real")
                    db.commit()
            r = subprocess.run([sys.executable, str(SCRIPT), "--before", str(paths[0]), "--after", str(paths[1]),
                                "--report", "monthly-revenue"], capture_output=True, text=True, timeout=10)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)["changed"], [])

    def test_finite_reals_and_null_detail_controls(self):
        self.assertEqual(self.gate([1.25, 2.5], [1.25, 2.5]).returncode, 0)
        self.assertEqual(self.gate([1.25, 2.5], [1.25, 3.5]).returncode, 1)
        self.assertEqual(self.gate([None], [None], report="orders-by-id").returncode, 0)
        self.assertEqual(self.gate(["Infinity"], ["Infinity"], report="orders-by-id").returncode, 0)

class PostgreSQLNumericTransportTests(unittest.TestCase):
    def read(self, kind, value, report="orders-by-id", numeric=None):
        # Exercise the actual transport decoder and comparator with trusted
        # synthetic psql stdout, without connecting to a database.
        if numeric is None:
            numeric = kind in {"numeric", "real", "double precision"}
        cell = [kind, value, numeric]
        tagged = [["integer", "1", False], ["text", "month", False], cell] if report=="orders-by-id" else [["text", "month", False], cell]
        result = subprocess.CompletedProcess([], 0, json.dumps(tagged)+"\n", "")
        with tempfile.TemporaryDirectory() as folder, patch("schema_drift.Path.is_socket", return_value=True), \
             patch("schema_drift.which", return_value="/fixture/psql"), patch("schema_drift.subprocess.run", return_value=result):
            reader = pg_reader(folder, 5432, "fixture_reader")
            return reader("fixture", report, "after")

    def test_postgres_special_numeric_result_rejected(self):
        for kind in ("numeric", "real", "double precision"):
            for value in ("NaN", "Infinity", "-Infinity"):
                with self.subTest(kind=kind, value=value), self.assertRaisesRegex(GateError, "after:.*non-finite") as cm:
                    self.read(kind, value)
                self.assertEqual(cm.exception.code, "nonfinite_result")

    def test_postgres_domain_numeric_marker_and_transport_validation(self):
        for value in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(value=value), self.assertRaises(GateError) as cm:
                self.read("money_nested", value, numeric=True)
            self.assertEqual(cm.exception.code, "nonfinite_result")
        self.assertEqual(next(iter(self.read("money_nested", "9007199254740993.01", numeric=True)[1].values()))[-1],
                         ("pg:money_nested", "9007199254740993.01"))
        self.assertEqual(next(iter(self.read("money_text", "Infinity", numeric=False)[1].values()))[-1],
                         ("pg:money_text", "Infinity"))
        for invalid in (1, "true", []):
            with self.subTest(invalid=invalid), self.assertRaises(GateError) as cm:
                self.read("money_nested", "NaN", numeric=invalid)
            self.assertEqual(cm.exception.code, "invalid_pg_result")

    def test_postgres_null_monthly_total_not_comparable(self):
        with self.assertRaises(GateError) as cm:
            self.read("numeric", None, "monthly-revenue")
        self.assertEqual(cm.exception.code, "indeterminate_total")

    def test_postgres_exact_decimal_and_literal_text_preserved(self):
        for kind,value in (("numeric","9007199254740993.01"),("text","Infinity"),("text","NaN")):
            columns, rows = self.read(kind,value)
            self.assertEqual(next(iter(rows.values()))[-1], ("pg:"+kind,value))
        self.assertEqual(next(iter(self.read("numeric",None)[1].values()))[-1],("null",None))

if __name__ == "__main__":
    unittest.main()
