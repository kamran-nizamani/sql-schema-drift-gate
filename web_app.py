"""Loopback-only browser interface for comparing two trusted SQLite snapshots."""

import argparse
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore
import time

from schema_drift import GateError, REPORTS, compare, read_snapshot

HOST = "127.0.0.1"
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_REPORT_BYTES = 2 * 1024 * 1024
MAX_SQLITE_VALUE_BYTES = 64 * 1024
ASSETS = Path(__file__).resolve().parent / "web"
NUMBER = re.compile(r"[0-9]{1,8}")
ERRORS = {
    "invalid_snapshot": "Not a readable standalone SQLite snapshot.",
    "wal_snapshot": "WAL-mode snapshot. Export a standalone rollback-journal copy.",
    "query_failed": "The selected report could not run on this snapshot. Check the required table or view, and value sizes.",
    "query_timeout": "The selected report exceeded the processing time limit.",
    "duplicate_key": "The report contains a duplicate key.",
    "null_key": "The report contains a null key.",
    "result_limit": "The report exceeded the row limit.",
    "result_byte_limit": "The report exceeded the size limit.",
    "invalid_columns": "The report returned invalid columns.",
    "column_mismatch": "The report columns differ between snapshots.",
}
ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}


class LocalServer(ThreadingHTTPServer):
    request_queue_size = 8

    def __init__(self, port):
        self.slots = BoundedSemaphore(3)
        super().__init__((HOST, port), Handler)
        self.local_host = f"{HOST}:{self.server_address[1]}"
        self.origin = f"http://{self.local_host}"

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    # No request logging: even paths, filenames, and report details stay private.
    protocol_version = "HTTP/1.0"

    def setup(self):
        self.request.settimeout(4)
        super().setup()

    def log_message(self, _format, *_args):
        pass

    def header(self, name):
        values = self.headers.get_all(name, [])
        return values[0] if len(values) == 1 else None

    def response(self, status, body, media):
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'self'; script-src 'self'; "
            "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        )
        self.end_headers()
        self.wfile.write(body)

    def json_response(self, status, payload):
        self.response(status, json.dumps(payload, ensure_ascii=True).encode(), "application/json; charset=utf-8")

    def fail(self, status, code, message):
        self.json_response(status, {"status": "error", "code": code, "message": message})

    def do_GET(self):
        if self.header("Host") != self.server.local_host:
            return self.fail(403, "invalid_host", "Open the local URL printed by the app.")
        route = ROUTES.get(self.path)
        if route is None:
            return self.fail(404, "not_found", "Page not found.")
        name, media = route
        self.response(200, (ASSETS / name).read_bytes(), media)

    def copy_file(self, path, remaining, deadline):
        with path.open("wb") as file:
            while remaining:
                available = deadline - time.monotonic()
                if available <= 0:
                    raise TimeoutError
                self.request.settimeout(min(4, available))
                chunk = self.rfile.read1(min(remaining, 65536))
                if not chunk:
                    raise EOFError
                file.write(chunk)
                remaining -= len(chunk)

    def do_POST(self):
        if (
            self.header("Host") != self.server.local_host
            or self.header("Origin") != self.server.origin
            or self.header("X-Drift-Request") != "1"
        ):
            return self.fail(403, "invalid_origin", "Submit from the local app tab.")
        if self.path != "/compare":
            return self.fail(404, "not_found", "Page not found.")
        if self.headers.get_all("Transfer-Encoding") or self.header("Content-Type") != "application/octet-stream":
            return self.fail(415, "invalid_upload", "Compare two SQLite snapshots using the form.")
        report = self.header("X-Drift-Report")
        if report not in REPORTS:
            return self.fail(400, "invalid_report", "Select a named report.")
        lengths = [self.header(name) for name in ("Content-Length", "X-Drift-Before-Bytes")]
        if any(not value or not NUMBER.fullmatch(value) for value in lengths):
            return self.fail(400, "invalid_upload", "Expected two snapshot files.")
        total, first = map(int, lengths)
        second = total - first
        if first < 20 or second < 20:
            return self.fail(400, "invalid_upload", "Both files must be standalone SQLite snapshots.")
        if max(first, second) > MAX_FILE_BYTES:
            return self.fail(413, "upload_limit", "Each snapshot must be 4 MiB or smaller.")
        try:
            with TemporaryDirectory(prefix="sql-drift-") as tmp:
                before, after = Path(tmp) / "before.sqlite3", Path(tmp) / "after.sqlite3"
                deadline = time.monotonic() + 12
                self.copy_file(before, first, deadline)
                self.copy_file(after, second, deadline)
                self.request.settimeout(4)
                result = compare(
                    before, after, report,
                    reader=partial(read_snapshot, max_value_bytes=MAX_SQLITE_VALUE_BYTES,
                                   max_result_bytes=MAX_REPORT_BYTES),
                )
        except (TimeoutError, EOFError):
            return self.fail(400, "incomplete_upload", "Snapshot upload did not complete.")
        except GateError as exc:
            side = str(exc).partition(":")[0]
            message = ERRORS.get(exc.code, "The selected report could not be verified.")
            if side in ("before", "after"):
                message = f"{side.capitalize()}: {message}"
            return self.fail(422, exc.code, message)
        except (OSError, UnicodeError):
            return self.fail(422, "snapshot_unreadable", "Could not read the uploaded snapshots.")
        self.json_response(200, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8011)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be in 1–65535")
    if not hasattr(sqlite3.Connection, "setlimit"):
        parser.error("the browser app needs Python 3.11+; the CLI still supports Python 3.10+")
    with LocalServer(args.port) as server:
        print(f"Open {server.origin} in your browser. Ctrl+C to stop.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
