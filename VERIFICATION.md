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

## PostgreSQL numeric domain follow-up (2026-12-29)

On the previous branch revision `122f92d`, actual PostgreSQL 17.12 standalone fixture queries produced three ordinary detail-drift classifications for nonfinite values in domains over numeric, real and double precision. Distinct databases with identical nested-domain NaN details incorrectly returned exit 0. The grouped monthly comparisons were already guarded because SUM returned a built-in numeric result. The finite decimal, null detail and literal-text domain controls passed on the baseline.

The query now classifies domain chains using PostgreSQL catalog type OIDs in the same read-only report transaction. A private boolean in each result cell marks numeric types and their domains; the decoder checks its shape, rejects special numeric values and removes the marker before comparison. The public report schema and finite declared type tags are unchanged. The native tests cover both report types, the equal nested-domain NaN case, exact finite decimal/nested-domain tags, nullable details and a domain over text containing literal Infinity. The standalone harness runs the exact emitted SQL; psql/socket framing remains simulated.

All 41 tests passed locally (29 offline SQLite/transport tests and 12 native PostgreSQL SQL tests), with Python 3.12.16 and PostgreSQL 17.12. Four prior failing native subcases now return exit 2 with `nonfinite_result`; controls still pass. The GitHub workflow continues to cover offline tests only. No production database, real customer data, psql/socket end-to-end run or general financial validation.

## PostgreSQL floating-point result precision (2026-12-30)

The previous query could report identical text for distinct stored double-precision values under the legacy `extra_float_digits = -3` session preference. With synthetic fixture values 1.000000000000001 and 1.000000000000002, both the order-detail and monthly-revenue comparisons returned exit 0 before the change. The query now selects precise floating-point output inside its existing read-only transaction. Both comparisons return exit 1 with distinct tagged values; a distinct copy containing identical values returns exit 0. See the [PostgreSQL floating-point output documentation](https://www.postgresql.org/docs/16/datatype-numeric.html#DATATYPE-FLOAT).

All 42 tests passed locally (29 offline tests and 13 native SQL tests) on PostgreSQL 17.12 in standalone mode. Because single-user mode does not apply per-database connection defaults, the test harness sets the corresponding initial session preference only for those fixture databases; the actual report SQL is unchanged. The same test fixtures set the database preference for normal psql connections. The new CI job runs those native integration tests against a fresh socket-only PostgreSQL 16 cluster on Ubuntu 24.04, separate from the system cluster, using the actual psql transport. Local socket verification remains unavailable; consult the branch's workflow run for the CI result. No customer data, external database or paid model is used.

## PostgreSQL date representation (2026-12-31 PKT)

Three fresh synthetic databases store DATE-valued report keys/fields, with SQL/DMY and SQL/MDY session defaults. In PostgreSQL 17.12, distinct dates 2026-01-02 (DMY) and 2026-02-01 (MDY) both rendered as 02/01/2026. Both report types therefore returned exit 0 on the previous revision. An identical date under different styles also produced false drift in both reports. Setting DateStyle to ISO, YMD transaction-locally distinguishes the stored dates and preserves equality of the identical-date control; the monthly report now identifies the distinct date keys as missing/new, and detail reports identify the changed date field.

The native standalone test supplies the fixture's initial per-database setting because single-user mode does not load it automatically. The native SQL and normal socket harness use the same fixtures and comparison SQL; local psql/socket transport remains simulated. All 43 local tests passed (29 offline and 14 native SQL). The comparison uses normalized session semantics, not a check of the application's configured date display. No production data or arbitrary temporal-type assurance.
