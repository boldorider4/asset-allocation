# SPDX-License-Identifier: AGPL-3.0-or-later
"""The user_real_estate migration script."""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_SCRIPT = REPO_ROOT / "scripts" / "v3.2.0_add_real_estate_table.py"
_SPEC = importlib.util.spec_from_file_location(
    "add_real_estate_table", _SCRIPT
)
assert _SPEC is not None and _SPEC.loader is not None
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
migrate = _MODULE.migrate


def _old_db(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE user_positions ("
            "username TEXT NOT NULL, bucket TEXT NOT NULL, "
            "position_idx INTEGER NOT NULL, name TEXT NOT NULL, "
            "short_name TEXT, isin TEXT, value REAL, shares REAL, "
            "broker TEXT, dmem REAL, usavn REAL, dmem_other REAL, "
            "PRIMARY KEY (username, bucket, position_idx))"
        )
        conn.execute(
            "INSERT INTO user_positions "
            "(username, bucket, position_idx, name, short_name, value, "
            "broker) VALUES "
            "('alice', 'real_estate_portfolio', 0, 'Home', 'H', "
            "350000, 'realestate')"
        )
        conn.execute(
            "INSERT INTO user_positions "
            "(username, bucket, position_idx, name, value, broker) "
            "VALUES ('alice', 'cash_portfolio', 0, 'Cash', 100, 'scalable')"
        )


def _columns(path: Path) -> set[str]:
    with sqlite3.connect(path) as conn:
        return {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(user_real_estate)")
        }


class TestAddRealEstateTable(unittest.TestCase):
    def test_creates_table_and_moves_legacy_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "asalloc.db"
            _old_db(db)
            created, moved = migrate(db)
            self.assertTrue(created)
            self.assertEqual(moved, 1)
            self.assertEqual(
                _columns(db),
                {
                    "username",
                    "position_idx",
                    "name",
                    "short_name",
                    "equity",
                    "value",
                    "debt",
                },
            )
            with sqlite3.connect(db) as conn:
                real_estate = conn.execute(
                    "SELECT username, position_idx, name, short_name, "
                    "equity, value, debt FROM user_real_estate"
                ).fetchall()
                cash = conn.execute(
                    "SELECT bucket, name FROM user_positions"
                ).fetchall()
            self.assertEqual(
                real_estate,
                [("alice", 0, "Home", "H", 350000.0, 350000.0, 0.0)],
            )
            self.assertEqual(cash, [("cash_portfolio", "Cash")])

    def test_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "asalloc.db"
            _old_db(db)
            self.assertEqual(migrate(db), (True, 1))
            self.assertEqual(migrate(db), (False, 0))
            with sqlite3.connect(db) as conn:
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM user_real_estate"
                    ).fetchone()[0],
                    1,
                )

    def test_existing_rows_win_over_legacy_copies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "asalloc.db"
            _old_db(db)
            with sqlite3.connect(db) as conn:
                conn.execute(
                    "CREATE TABLE user_real_estate ("
                    "username TEXT NOT NULL, position_idx INTEGER NOT NULL, "
                    "name TEXT NOT NULL, short_name TEXT, equity REAL, "
                    "value REAL, debt REAL, "
                    "PRIMARY KEY (username, position_idx))"
                )
                conn.execute(
                    "INSERT INTO user_real_estate VALUES "
                    "('alice', 0, 'Current Home', 'CH', 200000, 500000, 300000)"
                )
                conn.commit()
            created, moved = migrate(db)
            self.assertFalse(created)
            self.assertEqual(moved, 1)
            with sqlite3.connect(db) as conn:
                self.assertEqual(
                    conn.execute(
                        "SELECT name, equity, value, debt FROM user_real_estate"
                    ).fetchone(),
                    ("Current Home", 200000.0, 500000.0, 300000.0),
                )

    def test_dry_run_does_not_change_the_database(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "asalloc.db"
            _old_db(db)
            created, moved = migrate(db, dry_run=True)
            self.assertTrue(created)
            self.assertEqual(moved, 1)
            with sqlite3.connect(db) as conn:
                tables = {
                    str(row[0])
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
            self.assertNotIn("user_real_estate", tables)

    def test_missing_database_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                migrate(Path(tmp) / "missing.db")


if __name__ == "__main__":
    unittest.main()
