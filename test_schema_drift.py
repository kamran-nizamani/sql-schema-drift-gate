from contextlib import closing
import json
import sqlite3
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from make_demo import create_fixtures
from schema_drift import sqlite_error_kind, typed


class CLITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="sql-drift-test-")
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name) / "snapshots with # space"
        create_fixtures(cls.root)
        (cls.root / "bad.sqlite3").write_text("not a database")
        (cls.root / "corrupt.sqlite3").write_bytes(b"SQLite format 3\0" + b"\0" * 1024)
        # Pass the initial header check so SQLite itself detects the corruption.
        (cls.root / "malformed.sqlite3").write_bytes(
            b"SQLite format 3\0" + b"\x10\x00\x01\x01" + b"\0" * 4076
        )

    def gate_process(self, target, report="monthly-revenue", before="before", extra=()):
        return subprocess.run(
            [sys.executable, str(Path(__file__).with_name("schema_drift.py")),
             "--before", str(self.root / f"{before}.sqlite3"),
             "--after", str(self.root / f"{target}.sqlite3"), "--report", report, *extra],
            text=True, capture_output=True, timeout=10, check=False,
        )

    def run_gate(self, target, report="monthly-revenue", before="before", extra=()):
        p = self.gate_process(target, report, before, extra)
        return p.returncode, json.loads(p.stderr if p.returncode == 2 else p.stdout)

    def test_index_change_is_unchanged(self):
        rc, out = self.run_gate("index")
        self.assertEqual((rc, out["status"]), (0, "unchanged"))
        self.assertEqual((out["changed"], out["missing"], out["new"]), ([], [], []))

    def test_same_file_is_not_a_valid_comparison(self):
        rc, out = self.run_gate("before", extra=("--summary",))
        self.assertEqual((rc, out["status"], out["code"]),
                         (2, "error", "same_snapshot"))

    def test_same_file_aliases_are_not_a_valid_comparison(self):
        original = self.root / "before.sqlite3"
        symlink = self.root / "same-symlink.sqlite3"
        hardlink = self.root / "same-hardlink.sqlite3"
        for alias, link in ((symlink, symlink.symlink_to), (hardlink, hardlink.hardlink_to)):
            with self.subTest(alias=alias.name):
                try:
                    link(original)
                except (OSError, NotImplementedError):
                    self.skipTest("Filesystem does not permit this link type")
                try:
                    rc, out = self.run_gate(alias.stem, extra=("--summary",))
                    self.assertEqual((rc, out["status"], out["code"]),
                                     (2, "error", "same_snapshot"))
                finally:
                    alias.unlink()

    def test_distinct_identical_copy_is_valid(self):
        shutil.copyfile(self.root / "before.sqlite3", self.root / "identical-copy.sqlite3")
        rc, out = self.run_gate("identical-copy")
        self.assertEqual((rc, out["status"]), (0, "unchanged"))

    def test_cyclic_or_dangling_snapshot_paths_are_structured_errors(self):
        links = {
            "self-loop": "self-loop.sqlite3",
            "cycle-a": "cycle-b.sqlite3",
            "cycle-b": "cycle-a.sqlite3",
            "dangling": "absent.sqlite3",
        }
        created = []
        try:
            for name, target in links.items():
                path = self.root / f"{name}.sqlite3"
                try:
                    path.symlink_to(target)
                except (OSError, NotImplementedError):
                    self.skipTest("Filesystem does not permit symlink creation")
                created.append(path)
            for name in links:
                for side in ("before", "after"):
                    with self.subTest(link=name, side=side):
                        before = name if side == "before" else "before"
                        after = name if side == "after" else "index"
                        p = self.gate_process(after, before=before, extra=("--summary",))
                        self.assertEqual(p.returncode, 2, p.stderr)
                        self.assertEqual(p.stdout, "")
                        out = json.loads(p.stderr)
                        self.assertEqual((out["status"], out["code"]), ("error", "invalid_snapshot"))
                        self.assertTrue(out["message"].startswith(f"{side}:"))
        finally:
            for path in created:
                path.unlink()

    def test_symlink_to_distinct_snapshot_remains_valid(self):
        alias = self.root / "index-alias.sqlite3"
        try:
            alias.symlink_to("index.sqlite3")
        except (OSError, NotImplementedError):
            self.skipTest("Filesystem does not permit symlink creation")
        try:
            rc, out = self.run_gate(alias.stem)
            self.assertEqual((rc, out["status"]), (0, "unchanged"))
        finally:
            alias.unlink()

    def test_successful_sql_flags_join_fanout(self):
        rc, out = self.run_gate("fanout")
        self.assertEqual((rc, out["status"]), (1, "drift"))
        self.assertEqual(out["changed"], [{
            "key": [["text", "2026-11"]],
            "fields": {"revenue_cents": {
                "before": ["integer", "17000"], "after": ["integer", "29000"],
            }},
        }])
        self.assertEqual((out["new"], out["missing"]), ([], []))

    def test_typed_change_deleted_row_and_new_row_are_separate(self):
        rc, out = self.run_gate("changed", "orders-by-id")
        self.assertEqual(rc, 1)
        self.assertEqual(out["changed"][0]["fields"]["usd_cents"],
                         {"before": ["integer", "12000"], "after": ["real", 12000.0.hex()]})
        self.assertEqual(out["missing"][0]["key"], [["integer", "3"]])
        self.assertEqual(out["new"][0]["key"], [["integer", "4"]])

    def test_duplicate_key_is_not_drift(self):
        rc, out = self.run_gate("duplicate", "orders-by-id")
        self.assertEqual((rc, out["code"], out["status"]), (2, "duplicate_key", "error"))
        self.assertTrue(out["message"].startswith("after:"))

    def test_null_key_is_not_drift(self):
        rc, out = self.run_gate("null-key", "orders-by-id")
        self.assertEqual((rc, out["code"]), (2, "null_key"))

    def test_missing_non_sqlite_and_corrupt_are_invalid(self):
        for target in ("absent", "bad", "corrupt", "malformed"):
            with self.subTest(target=target):
                rc, out = self.run_gate(target)
                self.assertEqual((rc, out["code"]), (2, "invalid_snapshot"))

    def test_valid_snapshot_missing_view_is_query_failed(self):
        rc, out = self.run_gate("missing-view")
        self.assertEqual((rc, out["code"]), (2, "query_failed"))

    def test_snapshot_with_sidecars_is_rejected_without_writing(self):
        sidecar = self.root / "index.sqlite3-wal"
        sidecar.write_bytes(b"test sidecar")
        try:
            rc, out = self.run_gate("index")
            self.assertEqual((rc, out["code"]), (2, "snapshot_has_sidecars"))
            self.assertEqual(sidecar.read_bytes(), b"test sidecar")
        finally:
            sidecar.unlink()

    def test_closed_wal_mode_input_rejected_without_creating_sidecars(self):
        path = self.root / "closed-wal.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            db.executescript("CREATE TABLE t(a); INSERT INTO t VALUES (1);")
        source = path.read_bytes()
        self.assertEqual(source[18:20], b"\x02\x02")
        for suffix in ("-wal", "-shm"):
            self.assertFalse(Path(str(path) + suffix).exists())
        rc, out = self.run_gate("closed-wal")
        self.assertEqual((rc, out["code"]), (2, "wal_snapshot"))
        self.assertEqual(path.read_bytes(), source)
        for suffix in ("-wal", "-shm"):
            self.assertFalse(Path(str(path) + suffix).exists())

    def test_summary_reports_counts_without_row_data(self):
        rc, out = self.run_gate("fanout", extra=("--summary",))
        self.assertEqual((rc, out["status"], out["counts"]),
                         (1, "drift", {"changed": 1, "missing": 0, "new": 0}))
        self.assertTrue({"changed", "missing", "new"}.isdisjoint(out))
        for value in ("17000", "29000", "2026-11"):
            self.assertNotIn(value, json.dumps(out))

    def test_summary_redacts_sqlite_decode_error_row_text(self):
        # SQLite's built-in error includes the malformed TEXT value. Use a
        # synthetic marker, never sensitive data, to exercise the actual CLI.
        path = self.root / "invalid-text.sqlite3"
        shutil.copyfile(self.root / "before.sqlite3", path)
        with closing(sqlite3.connect(path)) as db:
            db.execute("UPDATE orders SET month = CAST(? AS TEXT) WHERE id = 1",
                       (b"SYNTHETIC_PRIVATE_MARKER\xff",))
            db.commit()
        for side in ("before", "after"):
            with self.subTest(side=side):
                before = "invalid-text" if side == "before" else "before"
                after = "invalid-text" if side == "after" else "index"
                p = self.gate_process(after, "orders-by-id", before, ("--summary",))
                self.assertEqual(p.returncode, 2)
                self.assertEqual(p.stdout, "")
                result = json.loads(p.stderr)
                self.assertEqual((result["status"], result["code"]), ("error", "query_failed"))
                self.assertTrue(result["message"].startswith(f"{side}:"))
                self.assertNotIn("SYNTHETIC_PRIVATE_MARKER", p.stderr)
        # Detailed mode can retain diagnostic context for private troubleshooting.
        p = self.gate_process("invalid-text", "orders-by-id")
        self.assertEqual(p.returncode, 2)
        self.assertIn("decode", json.loads(p.stderr)["message"].lower())

    def test_summary_redacts_filesystem_paths_from_snapshot_errors(self):
        path = self.root / "SYNTHETIC_PRIVATE_PATH.sqlite3"
        p = self.gate_process(path.stem, extra=("--summary",))
        self.assertEqual(p.returncode, 2)
        self.assertEqual(p.stdout, "")
        result = json.loads(p.stderr)
        self.assertEqual((result["status"], result["code"]), ("error", "invalid_snapshot"))
        self.assertTrue(result["message"].startswith("after:"))
        self.assertNotIn("SYNTHETIC_PRIVATE_PATH", p.stderr)

    def test_legacy_sqlite_error_without_code(self):
        for message, expected in (
            ("file is not a database", "invalid_snapshot"),
            ("database disk image is malformed", "invalid_snapshot"),
            ("unable to open database file", "invalid_snapshot"),
            ("interrupted", "query_timeout"),
            ("no such table: reporting_sales", "query_failed"),
        ):
            with self.subTest(message=message):
                error = sqlite3.DatabaseError(message)
                self.assertIsNone(getattr(error, "sqlite_errorcode", None))
                self.assertEqual(sqlite_error_kind(error), expected)

    def test_numeric_and_binary_protocol(self):
        self.assertEqual(typed(2**63 - 1), ("integer", "9223372036854775807"))
        self.assertEqual(typed(b"\x00\xff"), ("blob", "00ff"))
        self.assertEqual(typed(None), ("null", None))


if __name__ == "__main__":
    unittest.main()
