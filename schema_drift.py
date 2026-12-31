"""Compare report results between trusted SQLite snapshots or local PostgreSQL demo databases."""

import argparse
from contextlib import closing
import json
import os
import re
import subprocess
from shutil import which
from pathlib import Path
import sqlite3
import sys
import time

REPORTS = {
    "monthly-revenue": (
        "SELECT month, SUM(usd_cents) AS revenue_cents"
        " FROM reporting_sales GROUP BY month",
        ("month",),
    ),
    "orders-by-id": (
        "SELECT id, month, usd_cents FROM orders",
        ("id",),
    ),
}
# SQLite SUM coerces TEXT/BLOB inputs, which can hide a migration error.
# Keep the guards in the same grouped query, not independent scans.
# GROUP BY can merge distinct text labels under the source collation,
# or integer/real keys under numeric equality. Numeric equality also
# combines both signed REAL zero representations. Require an unambiguous
# representative for the gate's typed key comparison.
SQLITE_MONTHLY_REVENUE = (
    "SELECT month, SUM(usd_cents) AS revenue_cents,"
    " COUNT(CASE WHEN typeof(usd_cents) IN ('text', 'blob') THEN 1 END)"
    " AS invalid_monetary_inputs,"
    " COUNT(DISTINCT month COLLATE BINARY) AS binary_key_count,"
    " COUNT(DISTINCT typeof(month)) AS key_type_count,"
    " COUNT(DISTINCT CASE WHEN typeof(month)='real' AND month=0"
    " THEN schema_drift_real_zero_hex(month) END) AS zero_sign_count"
    " FROM reporting_sales GROUP BY month"
)
MAX_ROWS = 10_000
TIMEOUT_SECONDS = 10
DB_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,62}")
SQLITE_SIGNATURE = b"SQLite format 3\0"
# Built-in PostgreSQL types that can carry special numeric values.
PG_SPECIAL_NUMERIC_TYPES = frozenset({"pg:numeric", "pg:real", "pg:double precision"})
PG_SPECIAL_NUMERIC_VALUES = frozenset({"Infinity", "-Infinity", "NaN"})
REQUIRED_REPORT_VALUES = {"monthly-revenue": ("revenue_cents",)}


class GateError(ValueError):
    def __init__(self, code, message, *, summary_message=None):
        super().__init__(message)
        self.code = code
        self.summary_message = message if summary_message is None else summary_message


def typed(value):
    # Encode exactly in JSON, including integers outside JS's safe range.
    if value is None:
        return ("null", None)
    if type(value) is int:
        return ("integer", str(value))
    if type(value) is float:
        return ("real", value.hex())
    if type(value) is str:
        return ("text", value)
    if type(value) is bytes:
        return ("blob", value.hex())
    raise TypeError(f"Unexpected SQL result type: {type(value).__name__}")


def collect_records(rows, columns, key_columns, side, encode=typed, *, required_values=()):
    if (not columns or len(columns) != len(set(columns))
            or not (set(key_columns) | set(required_values)) <= set(columns)):
        raise GateError("invalid_columns", f"{side}: invalid report columns")
    indexes = tuple(columns.index(c) for c in key_columns)
    records = {}
    for n, raw_row in enumerate(rows, 1):
        if n > MAX_ROWS:
            raise GateError("result_limit", f"{side}: exceeded {MAX_ROWS} rows")
        row = tuple(map(encode, raw_row))
        key = tuple(row[i] for i in indexes)
        if any(part[0] == "null" for part in key):
            raise GateError("null_key", f"{side}: report has a null key")
        for column, (kind, value) in zip(columns, row):
            # SQLite SUM can turn different finite inputs into equal infinities.
            # PostgreSQL's tagged built-in numeric values can be special too.
            # Ordinary text such as a product named "Infinity" is not numeric.
            if ((kind == "real" and value in {"inf", "-inf", "nan"})
                    or (kind in PG_SPECIAL_NUMERIC_TYPES and value in PG_SPECIAL_NUMERIC_VALUES)):
                raise GateError("nonfinite_result", f"{side}: report contains a non-finite numeric value")
            # SQLite can return NULL for opposite infinities. A monthly
            # monetary total is not verifiable when NULL, whatever the cause.
            if column in required_values and kind == "null":
                raise GateError("indeterminate_total", f"{side}: report contains a null monetary total")
        if key in records:
            raise GateError("duplicate_key", f"{side}: duplicate report key")
        records[key] = row
    return columns, records


def read_snapshot(path, report, side):
    sql, key_columns = REPORTS[report]
    try:
        try:
            resolved = Path(path).resolve(strict=True)
        except RuntimeError as exc:
            # Python 3.10–3.12 report symbolic-link loops as RuntimeError;
            # newer versions raise OSError, handled by the outer branch.
            # A path-resolution failure is not report drift.
            raise GateError("invalid_snapshot", f"{side}: cannot resolve snapshot path") from exc
        if not resolved.is_file():
            raise GateError("invalid_snapshot", f"{side}: expected a regular file")
        if any(resolved.with_name(resolved.name + suffix).exists()
               for suffix in ("-wal", "-shm", "-journal")):
            raise GateError("snapshot_has_sidecars", f"{side}: export a closed snapshot with no sidecars")
        with resolved.open("rb") as data:
            header = data.read(20)
        if header[:16] != SQLITE_SIGNATURE:
            raise GateError("invalid_snapshot", f"{side}: not a SQLite snapshot")
        if header[18:20] != b"\x01\x01":
            if b"\x02" in header[18:20]:
                raise GateError("wal_snapshot", f"{side}: export a non-WAL SQLite snapshot")
            raise GateError("invalid_snapshot", f"{side}: invalid SQLite file format version")
        deadline = time.monotonic() + TIMEOUT_SECONDS
        with closing(sqlite3.connect(resolved.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=1)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            if report == "monthly-revenue":
                # SQLite's normal equality and formatting erase the sign of
                # zero. Encode REAL zero exactly as typed() does, only in
                # the comparison SELECT (not in the source snapshot/view).
                db.create_function("schema_drift_real_zero_hex", 1, float.hex, deterministic=True)
                cur = db.execute(SQLITE_MONTHLY_REVENUE)
                # The guard counts are internal; preserve the public report
                # columns, keys, and JSON schema for valid inputs.
                columns = tuple(i[0] for i in cur.description[:-4])

                def checked_rows():
                    for month, total, invalid, binary_keys, key_types, zero_signs in cur:
                        if invalid:
                            raise GateError("invalid_monetary_input",
                                            f"{side}: monthly revenue includes nonnumeric SQLite storage types")
                        if binary_keys > 1 or key_types > 1 or zero_signs > 1:
                            raise GateError("ambiguous_group_key",
                                            f"{side}: a monthly revenue group combines distinct label values or storage types")
                        yield month, total

                rows = checked_rows()
            else:
                cur = db.execute(sql)
                columns = tuple(i[0] for i in cur.description)
                rows = cur
            return collect_records(rows, columns, key_columns, side,
                                   required_values=REQUIRED_REPORT_VALUES.get(report, ()))
    except OSError as exc:
        # OS errors can include an absolute snapshot path.
        raise GateError("invalid_snapshot", f"{side}: {exc}",
                        summary_message=f"{side}: cannot access the SQLite snapshot") from exc
    except sqlite3.DatabaseError as exc:
        code = sqlite_error_kind(exc)
        # SQLite errors can include source row text (e.g. invalid UTF-8).
        # Keep exact diagnostics for private detailed mode only.
        safe_detail = {
            "invalid_snapshot": "invalid or inaccessible SQLite snapshot",
            "query_timeout": "SQLite report query exceeded the time limit",
            "query_failed": "SQLite report query failed; check the report schema and data",
        }[code]
        raise GateError(code, f"{side}: {exc}",
                        summary_message=f"{side}: {safe_detail}") from exc


def sqlite_error_kind(exc):
    # Python 3.10 lacks the SQLite exception result-code attributes and
    # several result-code constants introduced in Python 3.11.
    number = getattr(exc, "sqlite_errorcode", None)
    if number is not None:
        primary = number & 255  # Extended SQLite codes retain the primary low byte.
        if primary in {sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_CANTOPEN}:
            return "invalid_snapshot"
        if primary == sqlite3.SQLITE_INTERRUPT:
            return "query_timeout"
    else:
        # Older Python exposes only SQLite's error string. Match known exact
        # SQLite messages; unfamiliar errors still fail the gate.
        message = str(exc)
        if message in {"file is not a database", "database disk image is malformed",
                       "unable to open database file"}:
            return "invalid_snapshot"
        if message == "interrupted":
            return "query_timeout"
    return "query_failed"


def pg_reader(socket_dir, port, user):
    socket_dir = Path(socket_dir)
    # libpq accepts comma-separated hosts; reject that before passing it to psql.
    if not socket_dir.is_absolute() or "," in str(socket_dir) or not socket_dir.is_dir():
        raise GateError("invalid_pg_locator", "Provide one absolute local PostgreSQL socket directory")
    if not 1 <= port <= 65535 or not DB_IDENTIFIER.fullmatch(user):
        raise GateError("invalid_pg_locator", "Invalid PostgreSQL port or user name")
    if not (socket_dir / f".s.PGSQL.{port}").is_socket():
        raise GateError("invalid_pg_locator", "No local PostgreSQL socket found at the selected port")

    def read_pg(database, report, side):
        if not DB_IDENTIFIER.fullmatch(database):
            raise GateError("invalid_pg_locator", f"{side}: provide a simple database name, not a URI or DSN")
        sql, key_columns = REPORTS[report]
        columns = {
            "monthly-revenue": ("month", "revenue_cents"),
            "orders-by-id": ("id", "month", "usd_cents"),
        }[report]
        tagged = ", ".join(
            f"pg_catalog.json_build_array(pg_catalog.pg_typeof(q.{c})::text, q.{c}::text, "
            f"pg_catalog.pg_typeof(q.{c})::pg_catalog.oid IN "
            "(SELECT type_oid FROM special_numeric_types))"
            for c in columns
        )
        query = (
            "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; "
            "SET LOCAL search_path = pg_catalog, public; "
            # Ensure distinct stored floats cannot collapse in text casts.
            "SET LOCAL extra_float_digits = 3; "
            # SQL/DMY and SQL/MDY can render different dates identically.
            # Use the same unambiguous date representation in both snapshots.
            "SET LOCAL DateStyle = 'ISO, YMD'; "
            f"SET LOCAL statement_timeout = '{TIMEOUT_SECONDS}s'; "
            # Follow domains of domains using catalog OIDs (rather than requiring
            # PostgreSQL 17's pg_basetype). The boolean is transport-only, so
            # finite values retain their declared type in the report JSON.
            "WITH RECURSIVE special_numeric_types(type_oid) AS ("
            " SELECT oid FROM pg_catalog.pg_type WHERE oid IN "
            " ('pg_catalog.numeric'::pg_catalog.regtype, 'pg_catalog.float4'::pg_catalog.regtype,"
            " 'pg_catalog.float8'::pg_catalog.regtype)"
            " UNION ALL SELECT t.oid FROM pg_catalog.pg_type AS t"
            " JOIN special_numeric_types AS s ON t.typbasetype = s.type_oid"
            ") "
            f"SELECT pg_catalog.json_build_array({tagged})::text FROM ("
            f"{sql} LIMIT {MAX_ROWS + 1}) AS q; ROLLBACK;"
        )
        env = {"PATH": os.defpath, "LC_ALL": "C.UTF-8", "PGCLIENTENCODING": "UTF8",
               "PGPASSFILE": "/dev/null", "PGCONNECT_TIMEOUT": "3"}
        # Locate first using the operator's PATH; give libpq a clean environment.
        psql = which("psql")
        if not psql:
            raise GateError("missing_psql", "Install PostgreSQL's psql client for local PostgreSQL mode")
        try:
            result = subprocess.run(
                [psql, "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1",
                 "-h", str(socket_dir), "-p", str(port), "-U", user, "-d", database, "-f", "-"],
                input=query, capture_output=True, encoding="utf-8", timeout=TIMEOUT_SECONDS + 5, env=env,
            )
        except subprocess.TimeoutExpired as exc:
            raise GateError("query_timeout", f"{side}: PostgreSQL exceeded the client time limit") from exc
        except (OSError, UnicodeError) as exc:
            raise GateError("query_failed", f"{side}: could not read the local PostgreSQL report") from exc
        if result.returncode:
            raise GateError("query_failed", f"{side}: PostgreSQL report failed (check local database access and report schema)")
        def decoded_rows():
            if not result.stdout:
                return
            for line in result.stdout.rstrip("\n").split("\n"):
                value = json.loads(line)
                if not isinstance(value, list) or len(value) != len(columns):
                    raise ValueError("unexpected columns")
                row = []
                for cell in value:
                    if (not isinstance(cell, list) or len(cell) != 3
                            or not isinstance(cell[0], str) or not cell[0]
                            or (cell[1] is not None and not isinstance(cell[1], str))
                            or type(cell[2]) is not bool):
                        raise ValueError("invalid tagged value")
                    if cell[2] and cell[1] in PG_SPECIAL_NUMERIC_VALUES:
                        raise GateError("nonfinite_result",
                                        f"{side}: report contains a non-finite numeric value")
                    row.append(("null", None) if cell[1] is None else ("pg:" + cell[0], cell[1]))
                yield row

        try:
            return collect_records(decoded_rows(), columns, key_columns, side, encode=lambda value: value,
                                   required_values=REQUIRED_REPORT_VALUES.get(report, ()))
        except GateError:
            raise
        except ValueError as exc:
            raise GateError("invalid_pg_result", f"{side}: invalid PostgreSQL result") from exc
    return read_pg


def compare(before, after, report, reader=read_snapshot):
    if reader is read_snapshot:
        # A typo or alias must not turn a migration comparison into a self-check.
        # samefile checks file identity, including hardlinks and symlinks.
        try:
            same_snapshot = Path(before).samefile(after)
        except OSError:
            # Preserve the normal side-specific invalid snapshot diagnostics.
            same_snapshot = False
        if same_snapshot:
            raise GateError("same_snapshot", "Provide two distinct SQLite snapshot files")
    columns, left = reader(before, report, "before")
    columns_after, right = reader(after, report, "after")
    if columns != columns_after:
        raise GateError("column_mismatch", "Report columns differ between snapshots")

    def row(value):
        return dict(zip(columns, value))

    changed = [
        {
            "key": key,
            "fields": {
                column: {"before": x, "after": y}
                for column, x, y in zip(columns, left[key], right[key]) if x != y
            },
        }
        for key in sorted(left.keys() & right.keys()) if left[key] != right[key]
    ]
    missing = [
        {"key": key, "row": row(left[key])} for key in sorted(left.keys() - right.keys())
    ]
    new = [
        {"key": key, "row": row(right[key])} for key in sorted(right.keys() - left.keys())
    ]
    return {
        "schema_version": 1,
        "report": report,
        "key_columns": REPORTS[report][1],
        "status": "drift" if changed or missing or new else "unchanged",
        "changed": changed,
        "missing": missing,
        "new": new,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", required=True)
    parser.add_argument("--after", required=True)
    parser.add_argument("--report", required=True, choices=sorted(REPORTS))
    parser.add_argument("--summary", action="store_true", help="emit counts only, without row keys or values")
    parser.add_argument("--pg-socket", help="opt in to local PostgreSQL; before/after are database names")
    parser.add_argument("--pg-port", type=int)
    parser.add_argument("--pg-user")
    ns = parser.parse_args(argv)
    if ns.pg_socket is None and any(x is not None for x in (ns.pg_port, ns.pg_user)):
        parser.error("--pg-port and --pg-user require --pg-socket")
    try:
        reader = read_snapshot
        if ns.pg_socket is not None:
            if ns.pg_user is None:
                parser.error("--pg-user is required with --pg-socket")
            if ns.before == ns.after:
                raise GateError("invalid_pg_locator", "Use different before and after PostgreSQL databases")
            reader = pg_reader(ns.pg_socket, 5432 if ns.pg_port is None else ns.pg_port, ns.pg_user)
        result = compare(ns.before, ns.after, ns.report, reader)
    except GateError as exc:
        print(json.dumps({"status": "error", "code": exc.code,
                          "message": exc.summary_message if ns.summary else str(exc)}),
              file=sys.stderr)
        return 2
    if ns.summary:
        result["counts"] = {name: len(result.pop(name)) for name in ("changed", "missing", "new")}
    print(json.dumps(result, indent=2, ensure_ascii=True))
    return int(result["status"] == "drift")


if __name__ == "__main__":
    raise SystemExit(main())
