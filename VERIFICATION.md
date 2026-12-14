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
