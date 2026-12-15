# Verification

Environment: Python 3.12.16, SQLite 3.53.1, native PostgreSQL 17.12 on Debian x86-64.

| Check | Verified result |
|---|---|
| SQLite CLI | 11 tests passed: unchanged index, fanout drift, typed diff, bad keys/views/files, summary redaction, rollback sidecar refusal, and closed WAL snapshot refusal without file or sidecar writes. |
| PostgreSQL standalone native SQL | 6 tests passed using the exact SQL emitted by the CLI with a simulated psql/socket transport: same index/fanout distinction, exact numeric value beyond integer-safe JavaScript precision, malformed targets, duplicate/null keys, and a write attempt through a view blocked by the read-only transaction. |
| Real PostgreSQL psql/socket end-to-end | Not verified: this execution environment returned “Operation not permitted” when the disposable server attempted to create a Unix socket. The full test command is included for a machine that permits local sockets. |
| Real business data, remote DB and production deployment | Not tested or included. |

The native test used the official Debian packaged PostgreSQL 17.12 server/client temporarily. No database binaries, initialized clusters, generated data, credentials or cache files are distributed in the ZIP. Every database fixture is generated from source.

Key finding from synthetic queries: creating an index did not change the report, while adding a one-to-many join silently raised November's revenue from 17,000 to 29,000 cents. The gate flagged that change, not merely a changed schema.

## Local browser app

- `python -m unittest -v`: 21 passed (11 original SQLite CLI + 10 browser
  API tests against the real loopback server); 6 optional PostgreSQL tests
  skipped during this browser check. No PostgreSQL browser feature is included.
- The HTTP fixture used three original timestamps. Grouping November 30
  20:00 UTC in Karachi's UTC+05:00 shifts one order into December: keyed
  November/December values 5,000/19,000 vs 17,000/7,000 cents. Both totals are
  24,000 cents, but the gate correctly reports two changed rows.
- Optional browser regression: install Playwright separately
  (`python -m pip install playwright`, then `python -m playwright install chromium`)
  and run `python scripts/browser_smoke.py`. Tested on Linux with Chromium
  158 using `--chromium /path/to/chromium`, 390 × 840 CSS viewport. The smoke
  selected real generated files, verified a new fixture's exact integers
  beyond JavaScript's safe range in downloaded JSON, rendered markup as
  plain text, checked unchanged and invalid cases, and displayed all three
  difference categories in Orders by ID. No Windows browser run is claimed.
