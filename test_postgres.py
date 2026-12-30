"""Integration tests against a disposable local-native PostgreSQL cluster."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
import os
import re
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from make_demo import CREATE, MIGRATIONS
from schema_drift import main


MODE = os.environ.get("RUN_POSTGRES_TESTS")
BINARIES = ("initdb", "postgres") if MODE == "standalone" else ("initdb", "pg_ctl", "psql")
RUN = subprocess.run
RESULT = re.compile(r'\t 1: json_build_array = "(.*)"\t\(typeid')
USER = "schema_drift_test"
PORT = 55432  # Only an isolated Unix socket is opened, never a TCP port.
SCRIPT = Path(__file__).with_name("schema_drift.py").resolve()


@unittest.skipUnless(MODE in {"1", "standalone"},
                     "set RUN_POSTGRES_TESTS=1 for the socket integration, or standalone for native SQL")
class PostgreSQLTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not all(shutil.which(tool) for tool in BINARIES):
            raise RuntimeError(f"Required PostgreSQL executables missing: {BINARIES}")
        cls.tmp = tempfile.TemporaryDirectory(prefix="schema-drift-pg-")
        cls.addClassCleanup(cls.tmp.cleanup)
        root = Path(cls.tmp.name)
        cls.data = root / "data"
        cls.socket = root / "sock"
        cls.socket.mkdir(mode=0o700)
        cls.checked(["initdb", "-D", str(cls.data), "-U", USER, "-A", "trust",
                     "--auth-host=reject", "--no-locale", "--encoding=UTF8"])
        if MODE != "standalone":
            options = f"-h '' -k {shlex.quote(str(cls.socket))} -p {PORT}"
            try:
                cls.checked(["pg_ctl", "-D", str(cls.data), "-l", str(root / "log"),
                             "-o", options, "-w", "start"])
            except RuntimeError as exc:
                log = root / "log"
                raise RuntimeError(f"{exc}\n{log.read_text() if log.exists() else ''}") from exc
            cls.addClassCleanup(cls.checked, ["pg_ctl", "-D", str(cls.data), "-w", "-m", "immediate", "stop"])
        fixtures = {
            "before": "",
            "index": MIGRATIONS["index"],
            "fanout": MIGRATIONS["fanout"],
            "duplicate": MIGRATIONS["duplicate"],
            "null_key": MIGRATIONS["null-key"],
            "numeric": """DROP VIEW reporting_sales;
                ALTER TABLE orders ALTER COLUMN usd_cents TYPE numeric(30,2);
                CREATE VIEW reporting_sales AS SELECT month, usd_cents FROM orders;
                UPDATE orders SET usd_cents = 9007199254740993.01 WHERE id=1;""",
            "numeric_nan": """DROP VIEW reporting_sales;
                ALTER TABLE orders ALTER COLUMN usd_cents TYPE numeric;
                CREATE VIEW reporting_sales AS SELECT month, usd_cents FROM orders;
                UPDATE orders SET usd_cents = 'NaN'::numeric WHERE id=1;""",
            "real_inf": """DROP VIEW reporting_sales;
                ALTER TABLE orders ALTER COLUMN usd_cents TYPE real;
                CREATE VIEW reporting_sales AS SELECT month, usd_cents FROM orders;
                UPDATE orders SET usd_cents = 'Infinity'::real WHERE id=1;""",
            "double_negative_inf": """DROP VIEW reporting_sales;
                ALTER TABLE orders ALTER COLUMN usd_cents TYPE double precision;
                CREATE VIEW reporting_sales AS SELECT month, usd_cents FROM orders;
                UPDATE orders SET usd_cents = '-Infinity'::double precision WHERE id=1;""",
            "domain_nan": """DROP VIEW reporting_sales;
                CREATE DOMAIN public.money_exact AS numeric;
                CREATE DOMAIN public.money_nested AS public.money_exact;
                ALTER TABLE orders ALTER COLUMN usd_cents TYPE public.money_nested;
                CREATE VIEW reporting_sales AS SELECT month, usd_cents FROM orders;
                UPDATE orders SET usd_cents = 'NaN' WHERE id=1;""",
            "domain_real_inf": """DROP VIEW reporting_sales;
                CREATE DOMAIN public.money_real AS real;
                ALTER TABLE orders ALTER COLUMN usd_cents TYPE public.money_real;
                CREATE VIEW reporting_sales AS SELECT month, usd_cents FROM orders;
                UPDATE orders SET usd_cents = 'Infinity' WHERE id=1;""",
            "domain_double_negative_inf": """DROP VIEW reporting_sales;
                CREATE DOMAIN public.money_double AS double precision;
                ALTER TABLE orders ALTER COLUMN usd_cents TYPE public.money_double;
                CREATE VIEW reporting_sales AS SELECT month, usd_cents FROM orders;
                UPDATE orders SET usd_cents = '-Infinity' WHERE id=1;""",
            "domain_finite": """DROP VIEW reporting_sales;
                CREATE DOMAIN public.money_exact AS numeric;
                CREATE DOMAIN public.money_nested AS public.money_exact;
                ALTER TABLE orders ALTER COLUMN usd_cents TYPE public.money_nested;
                CREATE VIEW reporting_sales AS SELECT month, usd_cents FROM orders;
                UPDATE orders SET usd_cents = 9007199254740993.01 WHERE id=1;
                UPDATE orders SET usd_cents = NULL WHERE id=2;""",
            "domain_text": """DROP VIEW reporting_sales;
                CREATE DOMAIN public.money_text AS text;
                ALTER TABLE orders ALTER COLUMN usd_cents TYPE public.money_text;
                CREATE VIEW reporting_sales AS SELECT month, usd_cents FROM orders;
                UPDATE orders SET usd_cents = 'Infinity' WHERE id=1;""",
            "null_total": "UPDATE orders SET usd_cents = NULL WHERE month='2026-11';",
            "literal_text": """DROP VIEW reporting_sales;
                ALTER TABLE orders ALTER COLUMN usd_cents TYPE text;
                CREATE VIEW reporting_sales AS SELECT month, usd_cents FROM orders;
                UPDATE orders SET usd_cents = 'Infinity' WHERE id=1;""",
            "mutator": """CREATE TABLE public.audit(checks int);
                INSERT INTO public.audit VALUES (0);
                CREATE FUNCTION public.bump(cents integer) RETURNS integer LANGUAGE plpgsql VOLATILE
                AS $$ BEGIN UPDATE public.audit SET checks=checks+1; RETURN cents; END; $$;
                DROP VIEW reporting_sales;
                CREATE VIEW reporting_sales AS SELECT month, public.bump(usd_cents) AS usd_cents FROM orders;""",
        }
        fixtures["numeric_nan_copy"] = fixtures["numeric_nan"]
        fixtures["domain_nan_copy"] = fixtures["domain_nan"]
        fixtures["domain_finite_copy"] = fixtures["domain_finite"]
        # Legacy database display settings must not make nearby, distinct
        # binary floating point values appear equal via their text casts.
        for name, amount in (("float_low_precision_a", "1.000000000000001"),
                             ("float_low_precision_b", "1.000000000000002")):
            fixtures[name] = f"""DROP VIEW reporting_sales;
                ALTER TABLE orders ALTER COLUMN usd_cents TYPE double precision;
                CREATE VIEW reporting_sales AS SELECT month, usd_cents FROM orders;
                UPDATE orders SET usd_cents=0 WHERE id=2;
                UPDATE orders SET usd_cents={amount} WHERE id=1;
                ALTER DATABASE {name} SET extra_float_digits = -3;"""
        fixtures["float_low_precision_copy"] = fixtures["float_low_precision_a"].replace(
            "ALTER DATABASE float_low_precision_a", "ALTER DATABASE float_low_precision_copy")
        # Different date ordering can serialize distinct dates to the same
        # text in SQL output style, and the same date to different text.
        for name, date, style in (
            ("date_style_dmy", "2026-01-02", "SQL, DMY"),
            ("date_style_mdy", "2026-02-01", "SQL, MDY"),
            ("date_style_copy", "2026-01-02", "SQL, MDY"),
        ):
            fixtures[name] = f"""DROP VIEW reporting_sales;
                ALTER TABLE orders ALTER COLUMN month TYPE date USING (month || '-01')::date;
                UPDATE orders SET month = DATE '{date}';
                CREATE VIEW reporting_sales AS SELECT month, usd_cents FROM orders;
                ALTER DATABASE {name} SET DateStyle = '{style}';"""
        pg_schema = CREATE.replace("orders(id,", "orders(id integer,").replace("NULL, usd_cents);", "NULL, usd_cents integer);")
        for name, migration in fixtures.items():
            cls.psql("postgres", f'CREATE DATABASE "{name}"')
            cls.psql(name, pg_schema + migration)

    @staticmethod
    def checked(args):
        result = subprocess.run(args, capture_output=True, text=True, timeout=50, check=False)
        if result.returncode != 0:
            raise RuntimeError(f"{args[0]} returned {result.returncode}: {result.stderr}")
        return result.stdout.strip()

    @classmethod
    def psql(cls, db, sql):
        if MODE == "standalone":
            result = cls.standalone(db, " ".join(sql.splitlines()))
            if result.returncode or re.search(r"\b(?:ERROR|FATAL|PANIC):", result.stderr):
                raise RuntimeError(f"Standalone fixture query failed: {result.stderr}")
            cell = re.search(r'\t 1: checks = "(.*?)"\t', result.stdout)
            return cell.group(1) if cell else result.stdout
        return cls.checked(["psql", "-X", "-qAtw", "-h", str(cls.socket), "-p", str(PORT), "-U", USER,
                            "-d", db, "-v", "ON_ERROR_STOP=1", "-c", sql])

    @classmethod
    def standalone(cls, db, query):
        # Official single-user mode is test-only, using a new fixture cluster.
        return RUN(["postgres", "--single", "-D", str(cls.data), db],
                   input=query + "\n", capture_output=True, text=True, timeout=20, check=False)

    def fake_transport(self, args, **kwargs):
        # Substitute only psql's socket transport; run the exact emitted SQL natively.
        self.assertEqual(args[args.index("-h") + 1], str(self.socket))
        self.assertIn("-w", args)
        self.assertIn("-X", args)
        self.assertNotIn("PGHOSTADDR", kwargs["env"])
        self.assertNotIn("PGSERVICE", kwargs["env"])
        self.assertNotIn("PGPASSWORD", kwargs["env"])
        database = args[args.index("-d") + 1]
        # Single-user mode does not load per-database connection settings.
        # Emulate only that initial session state for the low-precision
        # and date-style fixtures; the comparison SQL still runs unchanged.
        prefix = "SET extra_float_digits = -3; " if database.startswith("float_low_precision_") else ""
        if database.startswith("date_style_"):
            style = "SQL, DMY" if database == "date_style_dmy" else "SQL, MDY"
            prefix = f"SET DateStyle = '{style}'; "
        result = self.standalone(database, prefix + kwargs["input"])
        if result.returncode or re.search(r"\b(?:ERROR|FATAL|PANIC):", result.stderr):
            return subprocess.CompletedProcess(args, 1, "", result.stderr)
        rows = RESULT.findall(result.stdout)
        return subprocess.CompletedProcess(args, 0, "\n".join(rows) + ("\n" if rows else ""), "")

    def gate(self, after, report="monthly-revenue", socket=None, *, before="before"):
        args = ["--before", before, "--after", after, "--report", report, "--pg-socket",
                str(self.socket if socket is None else socket), "--pg-port", str(PORT), "--pg-user", USER]
        if MODE == "standalone":
            out, err = StringIO(), StringIO()
            with (patch("schema_drift.which", return_value="psql"),
                  patch("schema_drift.Path.is_socket", return_value=True),
                  patch("schema_drift.subprocess.run", side_effect=self.fake_transport),
                  redirect_stdout(out), redirect_stderr(err)):
                rc = main(args)
            return rc, json.loads(err.getvalue() if rc == 2 else out.getvalue())
        result = RUN([sys.executable, str(SCRIPT), *args], text=True, capture_output=True, timeout=20, check=False)
        return result.returncode, json.loads(result.stderr if result.returncode == 2 else result.stdout)

    def test_index_preserves_result(self):
        rc, out = self.gate("index")
        self.assertEqual((rc, out["status"], out["changed"]), (0, "unchanged", []))

    def test_fanout_drifts_with_same_key(self):
        rc, out = self.gate("fanout")
        self.assertEqual((rc, out["status"]), (1, "drift"))
        self.assertEqual(out["changed"], [{
            "key": [["pg:text", "2026-11"]],
            "fields": {"revenue_cents": {"before": ["pg:bigint", "17000"], "after": ["pg:bigint", "29000"]}},
        }])

    def test_numeric_exact_beyond_js_safe_integer(self):
        rc, out = self.gate("numeric", "orders-by-id")
        self.assertEqual(rc, 1)
        self.assertEqual(out["changed"][0]["fields"]["usd_cents"], {
            "before": ["pg:integer", "12000"], "after": ["pg:numeric", "9007199254740993.01"],
        })

    def test_distinct_floats_cannot_compare_equal_due_to_database_display_precision(self):
        for report, column in (("orders-by-id", "usd_cents"),
                               ("monthly-revenue", "revenue_cents")):
            with self.subTest(report=report):
                rc, out = self.gate("float_low_precision_b", report, before="float_low_precision_a")
                self.assertEqual((rc, out["status"]), (1, "drift"), out)
                self.assertEqual(out["changed"][0]["fields"][column], {
                    "before": ["pg:double precision", "1.000000000000001"],
                    "after": ["pg:double precision", "1.000000000000002"],
                })
                rc, out = self.gate("float_low_precision_copy", report, before="float_low_precision_a")
                self.assertEqual((rc, out["status"]), (0, "unchanged"), out)

    def test_date_style_cannot_hide_distinct_dates_or_create_false_drift(self):
        for report in ("orders-by-id", "monthly-revenue"):
            with self.subTest(report=report, case="different dates"):
                rc, out = self.gate("date_style_mdy", report, before="date_style_dmy")
                self.assertEqual((rc, out["status"]), (1, "drift"), out)
                if report == "orders-by-id":
                    self.assertEqual(len(out["changed"]), 3)
                    self.assertEqual(out["changed"][0]["fields"]["month"], {
                        "before": ["pg:date", "2026-01-02"], "after": ["pg:date", "2026-02-01"],
                    })
                else:
                    self.assertEqual((len(out["missing"]), len(out["new"]), out["changed"]), (1, 1, []))
                    self.assertEqual(out["missing"][0]["key"], [["pg:date", "2026-01-02"]])
                    self.assertEqual(out["new"][0]["key"], [["pg:date", "2026-02-01"]])
                    self.assertEqual(out["missing"][0]["row"]["revenue_cents"], ["pg:bigint", "24000"])
                    self.assertEqual(out["new"][0]["row"]["revenue_cents"], ["pg:bigint", "24000"])
            with self.subTest(report=report, case="same date with different style"):
                rc, out = self.gate("date_style_copy", report, before="date_style_dmy")
                self.assertEqual((rc, out["status"]), (0, "unchanged"), out)

    def test_native_nonfinite_values_and_totals_require_review(self):
        for target in ("numeric_nan", "real_inf", "double_negative_inf"):
            for report in ("orders-by-id", "monthly-revenue"):
                with self.subTest(target=target, report=report):
                    rc, out = self.gate(target, report)
                    self.assertEqual(rc, 2, out)
                    self.assertEqual(out["code"], "nonfinite_result")
                    self.assertEqual(out["message"], "after: report contains a non-finite numeric value")

    def test_native_equal_nan_totals_are_not_verified_equality(self):
        # Distinct fixture databases can return the same tagged NaN result.
        for report in ("orders-by-id", "monthly-revenue"):
            with self.subTest(report=report):
                rc, out = self.gate("numeric_nan_copy", report, before="numeric_nan")
                self.assertEqual(rc, 2, out)
                self.assertEqual(out["code"], "nonfinite_result")
                self.assertTrue(out["message"].startswith("before:"))

    def test_native_null_total_and_nullable_detail_remain_distinct(self):
        rc, out = self.gate("null_total")
        self.assertEqual(rc, 2, out)
        self.assertEqual(out["code"], "indeterminate_total")
        rc, out = self.gate("null_total", "orders-by-id")
        self.assertEqual((rc, out["status"]), (1, "drift"))
        self.assertEqual(out["changed"][0]["fields"]["usd_cents"]["after"], ["null", None])

    def test_native_text_named_infinity_is_not_a_numeric_special_value(self):
        rc, out = self.gate("literal_text", "orders-by-id")
        self.assertEqual((rc, out["status"]), (1, "drift"))
        self.assertEqual(out["changed"][0]["fields"]["usd_cents"]["after"], ["pg:text", "Infinity"])

    def test_domain_special_values_are_not_normal_drift_or_equal_results(self):
        for target in ("domain_nan", "domain_real_inf", "domain_double_negative_inf"):
            for report in ("orders-by-id", "monthly-revenue"):
                with self.subTest(target=target, report=report):
                    rc, out = self.gate(target, report)
                    self.assertEqual((rc, out.get("code")), (2, "nonfinite_result"), out)
        for report in ("orders-by-id", "monthly-revenue"):
            with self.subTest(equal_nan=report):
                rc, out = self.gate("domain_nan_copy", report, before="domain_nan")
                self.assertEqual((rc, out.get("code")), (2, "nonfinite_result"), out)
                self.assertTrue(out["message"].startswith("before:"))

    def test_finite_and_text_domains_preserve_declared_type_and_null(self):
        rc, out = self.gate("domain_finite", "orders-by-id")
        self.assertEqual((rc, out["status"]), (1, "drift"))
        self.assertEqual(out["changed"][0]["fields"]["usd_cents"]["after"],
                         ["pg:money_nested", "9007199254740993.01"])
        self.assertEqual(out["changed"][1]["fields"]["usd_cents"]["after"], ["null", None])
        rc, out = self.gate("domain_finite_copy", "orders-by-id", before="domain_finite")
        self.assertEqual((rc, out["status"]), (0, "unchanged"))
        rc, out = self.gate("domain_text", "orders-by-id")
        self.assertEqual((rc, out["status"]), (1, "drift"))
        self.assertEqual(out["changed"][0]["fields"]["usd_cents"]["after"],
                         ["pg:money_text", "Infinity"])

    def test_valid_socket_cannot_be_combined_with_tcp_host(self):
        for target, socket in (
            ("index", f"{self.socket},localhost"),
            ("postgresql://localhost/index", self.socket),
            ("host=localhost dbname=index", self.socket),
            ("index", "localhost"),
            ("before", self.socket),
        ):
            with self.subTest(target=target, socket=socket):
                rc, out = self.gate(target, socket=socket)
                self.assertEqual((rc, out["code"]), (2, "invalid_pg_locator"))

    def test_bad_keys_are_errors(self):
        for target, code in (("duplicate", "duplicate_key"), ("null_key", "null_key")):
            with self.subTest(target=target):
                rc, out = self.gate(target, "orders-by-id")
                self.assertEqual((rc, out["code"]), (2, code))

    def test_report_transaction_blocks_write_even_through_view(self):
        rc, out = self.gate("mutator")
        self.assertEqual((rc, out["code"]), (2, "query_failed"))
        self.assertEqual(self.psql("mutator", "TABLE public.audit"), "0")


if __name__ == "__main__":
    unittest.main()
