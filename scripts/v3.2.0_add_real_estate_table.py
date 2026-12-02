#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Create ``user_real_estate`` and move legacy Real Estate Equity rows.

Real Estate Equity positions used to live in ``user_positions`` like any
other manual position. They now have their own table with the gross home
``value``, the mortgage ``debt`` and the derived ``equity`` (``value -
debt``). This migration creates that table and copies every existing
``real_estate_portfolio`` row out of ``user_positions``, assuming no
mortgage (``debt = 0``, ``equity = value``).

Usage::

    python scripts/v3.2.0_add_real_estate_table.py --db-file asalloc.db

The migration is idempotent: an existing table is kept, rows already in
it win, and the script exits successfully when there is nothing to do.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_TABLE = "user_real_estate"
_SOURCE_TABLE = "user_positions"
_BUCKET = "real_estate_portfolio"

_CREATE_SQL = (
    f"CREATE TABLE IF NOT EXISTS {_TABLE} ("
    "username TEXT NOT NULL, "
    "position_idx INTEGER NOT NULL, "
    "name TEXT NOT NULL, "
    "short_name TEXT, "
    "equity REAL, "
    "value REAL, "
    "debt REAL, "
    "PRIMARY KEY (username, position_idx))"
)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        is not None
    )


def _legacy_count(conn: sqlite3.Connection) -> int:
    if not _table_exists(conn, _SOURCE_TABLE):
        return 0
    return int(
        conn.execute(
            f"SELECT COUNT(*) FROM {_SOURCE_TABLE} WHERE bucket = ?",
            (_BUCKET,),
        ).fetchone()[0]
    )


def migrate(db_file: Path, *, dry_run: bool = False) -> tuple[bool, int]:
    """Create the table and move legacy rows.

    Returns ``(table_was_created, moved_rows)``. In a dry run the values
    describe what *would* happen and the database is left untouched.
    """
    if not db_file.is_file():
        raise FileNotFoundError(f"database not found: {db_file}")
    conn = sqlite3.connect(str(db_file))
    try:
        created = not _table_exists(conn, _TABLE)
        legacy = _legacy_count(conn)
        if dry_run:
            return created, legacy

        conn.execute(_CREATE_SQL)
        if _table_exists(conn, _SOURCE_TABLE):
            conn.execute(
                f"INSERT OR IGNORE INTO {_TABLE} "
                "(username, position_idx, name, short_name, equity, value, debt) "
                f"SELECT username, position_idx, name, short_name, "
                "value, value, 0.0 "
                f"FROM {_SOURCE_TABLE} WHERE bucket = ?",
                (_BUCKET,),
            )
            conn.execute(
                f"DELETE FROM {_SOURCE_TABLE} WHERE bucket = ?",
                (_BUCKET,),
            )
        conn.commit()
        return created, legacy
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Create user_real_estate and move legacy real-estate rows "
            "out of user_positions."
        )
    )
    parser.add_argument(
        "--db-file",
        required=True,
        type=Path,
        help="SQLite database file.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would change without modifying the database.",
    )
    args = parser.parse_args(argv)

    try:
        created, moved = migrate(args.db_file, dry_run=args.dry_run)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.dry_run:
        if created:
            print(f"{_TABLE} is missing; would create it")
        if moved:
            print(f"would move {moved} real-estate row(s) out of {_SOURCE_TABLE}")
        if not created and not moved:
            print("nothing to do")
        print("(dry run: nothing was written)")
        return 0

    if created:
        print(f"created {_TABLE}")
    if moved:
        print(f"moved {moved} real-estate row(s) out of {_SOURCE_TABLE}")
    if not created and not moved:
        print("nothing to do")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
