# SQL Schema Drift Gate

A local CLI for catching **changes in report answers** after a database migration, even when the SQL still runs successfully. The first demo catches a join that silently double-counts one order. This isn't a general schema diff or a production database monitor.

## Run the SQLite demo

Python 3.10+; no Python packages to install.

```sh
python make_demo.py demo-snapshots
python schema_drift.py --before demo-snapshots/before.sqlite3 --after demo-snapshots/index.sqlite3 --report monthly-revenue
python schema_drift.py --before demo-snapshots/before.sqlite3 --after demo-snapshots/fanout.sqlite3 --report monthly-revenue
python schema_drift.py --before demo-snapshots/before.sqlite3 --after demo-snapshots/fanout.sqlite3 --report monthly-revenue --summary
python -m unittest -v
```

- Exit **0**: report rows unchanged, e.g. adding an index.
- Exit **1**: a keyed row was added, removed or changed. In the demo, November changes **17,000 → 29,000 cents**; December is unchanged. Try the `orders-by-id` report with the generated `changed.sqlite3` fixture to see all three categories.
- Exit **2**: the gate couldn't verify the result, e.g. a missing view, invalid snapshot, duplicate/null key, indeterminate total, non-finite numeric output or resource limit. Treat this as a failed gate, not as proof that results match.

By default, stdout contains full typed result differences. Use `--summary` for success and drift output containing only counts rather than row keys and values. Errors are JSON on stderr. In summary mode, underlying SQLite and filesystem exception text is replaced with a side-specific diagnostic and error code, since raw errors can include row values or snapshot paths. Use detailed mode privately for troubleshooting. Result schema version is 1; summary output replaces the three detail arrays with a `counts` object.

### Numeric result guard

A successful SQL query does not guarantee that its result is meaningful. Even distinct finite floating-point inputs can overflow to the same infinity in [SQLite SUM](https://www.sqlite.org/lang_aggfunc.html). The gate rejects observed non-finite SQLite real values and PostgreSQL numeric/real/double-precision special values (including domains based on those types) ([PostgreSQL numeric types](https://www.postgresql.org/docs/current/datatype-numeric.html)) with exit 2, `nonfinite_result`; it does not treat such equality as verified. It also rejects a returned NULL monthly revenue total (`indeterminate_total`), since that could be an all-null group or an indeterminate sum. Missing groups and ordinary nullable order detail fields retain their existing meanings. The check applies to returned scalar report rows, not all underlying column values or arbitrary custom/composite PostgreSQL types. Domain chains are resolved by catalog type OIDs; finite domain values retain their declared type tag, and text domains containing a literal such as Infinity are not rejected as numeric. It does not validate numerical accuracy or convert text into numbers. These new diagnostics contain no row data in either output mode. The PostgreSQL 17.12 standalone native-engine regressions now exercise the guard with actual non-finite numeric values and grouped results, including equal NaN values across two distinct databases; see [verification](VERIFICATION.md#postgresql-numeric-guard-follow-up-2026-12-29) and [domain regression](VERIFICATION.md#postgresql-numeric-domain-follow-up-2026-12-29). Those local runs substituted psql/socket transport; the separate PostgreSQL CI job is intended to verify the complete path.

For SQLite monthly revenue, the gate also rejects TEXT and BLOB monetary inputs with exit 2 (`invalid_monetary_input`). SQLite's SUM can silently coerce a numeric-looking string or interpret invalid text/blob as zero, so equal totals alone are not evidence of a valid numeric report. The storage-type check runs inside the same grouped query and does not change the result JSON for valid inputs. Numeric affinity that actually stores a number as INTEGER or REAL is accepted; NULL values alongside a valid numeric value retain normal SUM semantics. This check is specific to the reported SQLite monetary inputs, not arbitrary SQLite columns, PostgreSQL values or order-detail text/blob comparisons. It does not validate source data provenance or monetary accuracy. SQLite monthly revenue additionally rejects groups combining distinct binary month labels or distinct stored month types (exit 2, `ambiguous_group_key`). For example, NOCASE or RTRIM grouping can combine different text spellings, while numeric grouping can combine INTEGER and REAL keys; SQLite can then return a single arbitrary representative that hides changed labels. The checks use binary distinct values and distinct storage types within the original group, without changing its grouping semantics, public JSON, or row-free error. Repeated identical labels, actual numeric affinity, and separately grouped typed keys remain supported. The query also counts exact hexadecimal representations of REAL zero within each group, using a read-only connection-local function, so a group that combines positive and negative floating zero cannot silently pass. A single observed zero sign retains the existing typed key encoding. This is a conservative guard for observed SQLite grouped keys, not PostgreSQL collation validation or a claim about representations that SQLite itself has normalized before the report.

## PostgreSQL: local development only

For **two trusted, isolated fixture databases** in the same local cluster, use a trusted `psql` on PATH. Provide a single absolute Unix socket directory and a local role with read access to the report tables/views. The app never accepts a TCP host, remote URI, DSN, password or arbitrary SQL. It disables interactive password prompts and does not inherit libpq connection environment variables. Before using it normally, run the actual socket integration test below on your machine.

```sh
python schema_drift.py --pg-socket /path/to/local/socket --pg-port 5432 --pg-user report_reader --before stage_before --after stage_after --report monthly-revenue --summary
RUN_POSTGRES_TESTS=1 python -m unittest -v
RUN_POSTGRES_TESTS=standalone python -m unittest -v
```

The socket integration needs standard Unix PostgreSQL binaries `initdb`, `pg_ctl` and `psql` on PATH, run under a normal non-root account. It creates and removes its own fixture cluster and does not listen on TCP. The standalone mode needs `initdb` and `postgres` and runs the exact report SQL in a native engine; the socket, psql transport and its framing are simulated in that mode. See [verification](VERIFICATION.md) for what actually ran.

Both modes expect the demo schema or equivalent trusted tables: `orders(id, month, usd_cents)` and `reporting_sales(month, usd_cents)`. Keep the before/after fixtures static and derived from the same source data. Read-only transactions are individual to each DB; they do not create a cross-database atomic snapshot. The test fixtures are synthetic, not production measurements.

## How it works

```mermaid
flowchart LR
    A[Named report + two trusted snapshots] --> B[Read-only SQLite or local PostgreSQL]
    B --> C[Typed row and key validation]
    C --> D[Compare changed, new, missing]
    D --> E[JSON detail or summary + exit code]
```

Pass two distinct SQLite snapshot files; the gate rejects the same file, including symlink and hardlink aliases, with exit 2 (`same_snapshot`). A separate identical copy remains valid, including through a symlink to that distinct file. Missing targets and symlink loops are invalid snapshots (exit 2), not report drift. SQLite snapshots must be closed, stable and in rollback-journal format without sidecars; WAL-mode headers are rejected even when the sidecars are absent. Export a standalone copy before passing it to the tool; never hand it a live DB or delete its journals. See [SQLite's URI options](https://sqlite.org/uri.html) and [SQLite database file format](https://sqlite.org/fileformat2.html). PostgreSQL uses [read-only repeatable-read transactions](https://www.postgresql.org/docs/17/sql-set-transaction.html), a statement timeout and a 10,000-row ceiling. It preserves numeric precision using PostgreSQL type tags and text rather than parsing values as JavaScript-style numbers. Each comparison transaction sets `extra_float_digits = 3` so a lower-precision database display preference cannot collapse nearby stored float values into equal text. This compares returned floating-point results, not exact decimal arithmetic or monetary accuracy. Each transaction also sets `DateStyle = 'ISO, YMD'` to prevent ambiguous day/month ordering from hiding a changed date or making unchanged dates differ. See [PostgreSQL date/time output](https://www.postgresql.org/docs/16/datatype-datetime.html#DATATYPE-DATETIME-OUTPUT). The gate compares results under these normalized session settings; it does not compare application-specific formatting or configuration, and does not canonicalize arbitrary temporal types or text columns. The CI workflow additionally exercises a disposable PostgreSQL 16 Unix-socket cluster using the real psql client on Ubuntu 24.04. The SQLite path also enforces a row ceiling and uses an elapsed-time progress handler.

The CLI is not intended to open attacker-controlled database files or run untrusted schema objects. The thresholds are not hard byte or memory limits. Type tags differ between database engines; comparisons are only within one engine. Report diffs can include sensitive data, so use synthetic inputs in demonstrations and keep ordinary detailed output private. No cross-engine equality, performance benchmark, deployment, cloud database, migration diagnosis or comprehensive security review is claimed.
