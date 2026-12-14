"""Generate fresh, synthetic-only demo snapshots in a new directory."""

import argparse
from contextlib import closing
from pathlib import Path
import sqlite3

CREATE = """
CREATE TABLE orders(id, month TEXT NOT NULL, usd_cents);
INSERT INTO orders VALUES(1,'2026-11',12000),(2,'2026-11',5000),(3,'2026-12',7000);
CREATE TABLE order_tags(order_id INTEGER NOT NULL, tag TEXT NOT NULL);
INSERT INTO order_tags VALUES(1,'web'),(1,'promotion'),(2,'web'),(3,'store');
CREATE VIEW reporting_sales AS SELECT month, usd_cents FROM orders;
"""
MIGRATIONS = {
    "before": "",
    "index": "CREATE INDEX orders_month ON orders(month);",
    "fanout": """DROP VIEW reporting_sales;
      CREATE VIEW reporting_sales AS SELECT o.month, o.usd_cents FROM orders AS o
      JOIN order_tags AS t ON t.order_id=o.id;""",
    "changed": """UPDATE orders SET usd_cents=12000.0 WHERE id=1;
      DELETE FROM orders WHERE id=3; INSERT INTO orders VALUES(4,'2027-01',1000);""",
    "duplicate": "INSERT INTO orders VALUES(1,'2027-01',1000);",
    "null-key": "INSERT INTO orders VALUES(NULL,'2027-01',1000);",
    "missing-view": "DROP VIEW reporting_sales;",
}


def create_fixtures(dest):
    dest.mkdir()  # Do not overwrite any user files.
    for name, migration in MIGRATIONS.items():
        with closing(sqlite3.connect(dest / f"{name}.sqlite3")) as db:
            db.executescript(CREATE + migration)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="a directory that does not exist yet")
    args = parser.parse_args()
    create_fixtures(args.output)
