# SQL Schema Drift Gate

A local browser app and CLI for catching **changes in report answers** after a database migration, even when the SQL still runs successfully. The first demo catches a join that silently double-counts one order. This isn't a general schema diff or a production database monitor.

## Run the local browser app

Requires Python 3.11+; no packages or accounts are needed. From this directory:

```sh
python web_app.py
```

On Windows, use `py -3.11 web_app.py` (or a newer installed version). Open
**http://127.0.0.1:8011** in your browser. If that port is occupied, pass
`--port 8012` and use the printed address.

1. Choose your **Before** and **After** SQLite snapshot files. Use trusted,
   closed standalone copies, up to **4 MiB per file**. Do not upload a live
   database or one copied without its required journal data; WAL-mode files
   are rejected. The browser accepts only SQLite files, not SQL text or a
   connection URL.
2. Choose **Monthly revenue** (`reporting_sales(month, usd_cents)`, matched by
   `month`) or **Orders by ID** (`orders(id, month, usd_cents)`, matched by
   `id`), then select **Compare snapshots**.
3. Read the **Changed**, **Missing** (present only before) and **New** (present
   only after) counts. The browser shows up to 50 differences and abbreviates
   long cell values; the JSON download preserves all returned typed values.
   An error means the report could not be verified, not that results matched.
   “Unchanged” only covers the chosen report, not the whole database.

To try it with generated inputs, run `python make_demo.py demo-snapshots`,
then select `before.sqlite3` and `fanout.sqlite3` for Monthly revenue. An
index-only comparison with `index.sqlite3` should report zero changes.

The server binds only to `127.0.0.1` and rejects browser comparisons from
other origins. Files travel only from your browser to the local Python process;
the app reads temporary copies and removes them during ordinary cleanup. The
original files are not modified. Report details may be sensitive: close the
tab after use and keep exported JSON private. Do not expose or proxy this
trusted-input app to the network; it is not a sandbox for untrusted databases.
The browser path retains the CLI's read-only SQLite connection, report
allowlist, row cap and progress timeout, with added SQLite value and report
size limits. PostgreSQL remains **CLI-only**.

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
- Exit **2**: the gate couldn't verify the result, e.g. a missing view, invalid snapshot, duplicate/null key or resource limit. Treat this as a failed gate, not as proof that results match.

By default, stdout contains full typed result differences. Use `--summary` for success and drift output containing only counts rather than row keys and values. Errors are JSON on stderr. Result schema version is 1; summary output replaces the three detail arrays with a `counts` object.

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

SQLite snapshots must be closed, stable and in rollback-journal format without sidecars; WAL-mode headers are rejected even when the sidecars are absent. Export a standalone copy before passing it to the tool; never hand it a live DB or delete its journals. See [SQLite's URI options](https://sqlite.org/uri.html) and [SQLite database file format](https://sqlite.org/fileformat2.html). PostgreSQL uses [read-only repeatable-read transactions](https://www.postgresql.org/docs/17/sql-set-transaction.html), a statement timeout and a 10,000-row ceiling. It preserves numeric precision using PostgreSQL type tags and text rather than parsing values as JavaScript-style numbers. The SQLite path also enforces a row ceiling and uses an elapsed-time progress handler.

The CLI is not intended to open attacker-controlled database files or run untrusted schema objects. The thresholds are not hard byte or memory limits. Type tags differ between database engines; comparisons are only within one engine. Report diffs can include sensitive data, so use synthetic inputs in demonstrations and keep ordinary detailed output private. No cross-engine equality, performance benchmark, deployment, cloud database, migration diagnosis or comprehensive security review is claimed.
