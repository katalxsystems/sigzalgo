#!/usr/bin/env python3
"""
Migration: Portfolio Basket Ledger

Adds portfolio_basket_ledger: the trades made for each saved basket, so a
basket knows what it holds even when the demat account holds more than the
basket does. Rebalance and repair previews read it.

A new table, so there is nothing to backfill and no existing value to keep.
init_db() in database/basket_db.py creates it too, but only for a database
opened after this ships; this script is what reaches installations that
upgrade with `git pull`.

Idempotent - safe to run more than once.

Usage:
    cd upgrade
    uv run migrate_basket_ledger.py           # Apply migration
    uv run migrate_basket_ledger.py --status  # Check status without changing anything
"""

import argparse
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

sys.path.insert(0, PROJECT_ROOT)
# Register the app's SQLite pragmas on this process's engines, so a migration
# waits for a write lock the way the running app does (GitHub issue #1726).
import _pragmas  # noqa: F401,E402
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import NullPool

LEDGER_TABLE = "portfolio_basket_ledger"
INDEX_NAME = "ix_portfolio_basket_ledger_basket_id"

SQLITE_DDL = """
CREATE TABLE portfolio_basket_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    basket_id INTEGER NOT NULL REFERENCES portfolio_basket(id) ON DELETE CASCADE,
    trade_date DATE NOT NULL,
    symbol VARCHAR(64) NOT NULL,
    exchange VARCHAR(16) NOT NULL,
    side VARCHAR(4) NOT NULL,
    quantity INTEGER NOT NULL,
    price FLOAT NOT NULL,
    charges FLOAT NOT NULL DEFAULT 0,
    external_id VARCHAR(100),
    order_id VARCHAR(100),
    source VARCHAR(20) NOT NULL DEFAULT 'external',
    note TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_basket_ledger_external_id UNIQUE (basket_id, external_id)
)
"""

POSTGRES_DDL = """
CREATE TABLE portfolio_basket_ledger (
    id SERIAL PRIMARY KEY,
    basket_id INTEGER NOT NULL REFERENCES portfolio_basket(id) ON DELETE CASCADE,
    trade_date DATE NOT NULL,
    symbol VARCHAR(64) NOT NULL,
    exchange VARCHAR(16) NOT NULL,
    side VARCHAR(4) NOT NULL,
    quantity INTEGER NOT NULL,
    price DOUBLE PRECISION NOT NULL,
    charges DOUBLE PRECISION NOT NULL DEFAULT 0,
    external_id VARCHAR(100),
    order_id VARCHAR(100),
    source VARCHAR(20) NOT NULL DEFAULT 'external',
    note TEXT,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_basket_ledger_external_id UNIQUE (basket_id, external_id)
)
"""


def resolve_sqlite_path(db_url):
    """Make a relative sqlite:/// path absolute against the project root.

    Run from upgrade/, a relative DATABASE_URL would otherwise point at
    upgrade/db/openalgo.db, which SQLAlchemy creates empty, and the migration
    would succeed against a database the app never opens.
    """
    prefix = "sqlite:///"
    if not db_url.startswith(prefix):
        return db_url
    path = db_url[len(prefix) :]
    if not path or path == ":memory:" or os.path.isabs(path):
        return db_url
    return prefix + os.path.join(PROJECT_ROOT, path)


def get_database_url():
    from dotenv import load_dotenv

    load_dotenv()
    return resolve_sqlite_path(os.getenv("DATABASE_URL", "sqlite:///db/openalgo.db"))


def table_exists(engine, table_name):
    return table_name in inspect(engine).get_table_names()


def index_exists(engine):
    if not table_exists(engine, LEDGER_TABLE):
        return False
    return INDEX_NAME in {idx["name"] for idx in inspect(engine).get_indexes(LEDGER_TABLE)}


def create_ledger_table(engine):
    if table_exists(engine, LEDGER_TABLE):
        print(f"  [SKIP] {LEDGER_TABLE} table already exists")
        return
    print(f"  [CREATE] Creating {LEDGER_TABLE} table...")
    ddl = SQLITE_DDL if "sqlite" in str(engine.url) else POSTGRES_DDL
    with engine.connect() as conn:
        conn.execute(text(ddl))
        conn.commit()
    print(f"  [OK] {LEDGER_TABLE} table created")


def create_index(engine):
    if index_exists(engine):
        print(f"  [SKIP] {INDEX_NAME} already exists")
        return
    print(f"  [CREATE] Creating {INDEX_NAME}...")
    with engine.connect() as conn:
        conn.execute(text(f"CREATE INDEX {INDEX_NAME} ON {LEDGER_TABLE} (basket_id)"))
        conn.commit()
    print(f"  [OK] {INDEX_NAME} created")


def status(engine):
    print()
    print("Basket ledger migration status")
    print("-" * 46)
    table = table_exists(engine, LEDGER_TABLE)
    index = index_exists(engine)
    print(f"  {LEDGER_TABLE:<38} {'present' if table else 'MISSING'}")
    print(f"  {INDEX_NAME:<38} {'present' if index else 'MISSING'}")
    if table:
        with engine.connect() as conn:
            rows = conn.execute(text(f"SELECT COUNT(*) FROM {LEDGER_TABLE}")).scalar()
        print(f"  {'existing data':<38} {rows} trade(s)")
    print("-" * 46)
    applied = table and index
    print("All changes applied." if applied else "Migration needed.")
    return applied


def main():
    parser = argparse.ArgumentParser(description="Portfolio basket ledger table migration")
    parser.add_argument(
        "--status", action="store_true", help="Report status without changing anything"
    )
    args = parser.parse_args()

    print()
    print("Portfolio Basket Ledger Migration")
    print("-" * 46)

    try:
        db_url = get_database_url()
        print(f"Database: {db_url.split('://')[0]}://...")
        engine = (
            create_engine(db_url, poolclass=NullPool)
            if "sqlite" in db_url
            else create_engine(db_url)
        )

        if args.status:
            return 0 if status(engine) else 1

        create_ledger_table(engine)
        create_index(engine)
        print()
        print("[OK] Basket ledger migration completed successfully!")
        return 0
    except Exception as e:
        print(f"\n[ERROR] Migration failed: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
