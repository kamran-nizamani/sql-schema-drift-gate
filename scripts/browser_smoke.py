"""Optional Playwright smoke: select real files, render results, export JSON."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from make_demo import create_fixtures
from web_app import LocalServer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium", help="Override the Playwright Chromium executable")
    parser.add_argument("--screenshot", type=Path, help="Optional 390 px result screenshot")
    args = parser.parse_args()
    with TemporaryDirectory() as tmp, LocalServer(0) as server, sync_playwright() as pw:
        root = Path(tmp) / "snapshots"
        create_fixtures(root)
        # Use a novel user-supplied pair, not only the canned CLI demo.
        markup_before = root / "markup-before.sqlite3"
        markup_after = root / "markup-after.sqlite3"
        month = '<b id="unsafe-canary">test label</b>'
        for snapshot, value in [(markup_before, 9007199254740993), (markup_after, 9007199254740995)]:
            with closing(sqlite3.connect(snapshot)) as db, db:
                db.execute("CREATE TABLE reporting_sales(month TEXT, usd_cents INTEGER)")
                db.execute("INSERT INTO reporting_sales VALUES (?, ?)", (month, value))
        bad = root / "bad.sqlite3"
        bad.write_bytes(b"this file is not a SQLite snapshot")
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        launch = {"headless": True}
        if args.chromium:
            launch["executable_path"] = args.chromium
        try:
            with pw.chromium.launch(**launch) as browser:
                page = browser.new_page(viewport={"width": 390, "height": 840}, accept_downloads=True)
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(server.origin)
                expect(page.get_by_role("heading", name="SQL Schema Drift Gate")).to_be_visible()

                def compare(before, after):
                    page.get_by_label("Before snapshot").set_input_files(before)
                    page.get_by_label("After snapshot").set_input_files(after)
                    page.get_by_role("button", name="Compare snapshots").click()

                compare(markup_before, markup_after)
                expect(page.get_by_role("status")).to_contain_text("Drift detected")
                expect(page.locator("#changed")).to_have_text("1")
                expect(page.locator("#differences")).to_contain_text(month.replace('"', '\\"'))
                expect(page.locator("#unsafe-canary")).to_have_count(0)
                assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
                with page.expect_download() as event:
                    page.get_by_role("button", name="Download detailed JSON").click()
                downloaded = json.loads(event.value.path().read_text())
                field = downloaded["changed"][0]["fields"]["revenue_cents"]
                assert field == {"before": ["integer", "9007199254740993"],
                                 "after": ["integer", "9007199254740995"]}

                compare(root / "before.sqlite3", root / "index.sqlite3")
                expect(page.get_by_role("status")).to_contain_text("Unchanged")
                expect(page.locator("#changed")).to_have_text("0")
                compare(root / "before.sqlite3", bad)
                expect(page.get_by_role("status")).to_contain_text("After: Not a readable")
                expect(page.get_by_role("button", name="Download detailed JSON")).to_be_hidden()

                page.get_by_label("Report", exact=True).select_option("orders-by-id")
                compare(root / "before.sqlite3", root / "changed.sqlite3")
                expect(page.get_by_role("status")).to_contain_text("Drift detected")
                for field in ("changed", "missing", "new"):
                    expect(page.locator(f"#{field}")).to_have_text("1")
                if args.screenshot:
                    page.screenshot(path=args.screenshot, full_page=True)
                assert not errors, errors
        finally:
            server.shutdown()
            thread.join()
    print("Browser smoke passed: real files, typed precision, JSON download, invalid/unchanged, 390 px.")


if __name__ == "__main__":
    main()
