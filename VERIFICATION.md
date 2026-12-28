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

## PostgreSQL numeric guard follow-up (2026-12-29)

The exact comparison SQL was exercised again against fresh disposable PostgreSQL 17.12 databases, using Python 3.12.16, the separately extracted Debian server/client packages, and the existing standalone native-engine harness. The full suite passed **38 tests**: 28 SQLite/synthetic-transport tests and 10 PostgreSQL native-SQL tests. The four added native tests cover:

- PostgreSQL `numeric` NaN, `real` positive infinity and `double precision` negative infinity as both order details and grouped monthly sums: exit 2, `nonfinite_result`.
- Two distinct synthetic databases with equal NaN details/totals: exit 2 rather than verified equality.
- An all-null monthly total: exit 2, `indeterminate_total`; nullable order details still show normal typed drift.
- A text detail literally named `Infinity`: normal typed drift, not a rejected numeric special value.

The same added tests were run against the pre-guard source revision `b72beb2`. Nine subcases failed: special values and null totals were reported as ordinary drift, and both identical-NaN reports incorrectly returned `unchanged` (exit 0). The text control passed. The current guard passed all nine subcases without changing production code. The native harness runs exact SQL but substitutes psql/socket transport; an actual local Unix socket creation in this environment was denied, so real psql/socket end-to-end remains unverified. No production data, server, secrets, or native binaries are included; the GitHub CI matrix still runs only SQLite and synthetic PostgreSQL transport tests.
