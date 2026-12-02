# SPDX-License-Identifier: AGPL-3.0-or-later
"""Constituents endpoint: sections, cells, icons, and the /constituents route.

The app routes need a login session: the cookie the login endpoint
hands out (``asalloc_sid=...``) travels with every protected request,
and the server acts on the session user.
"""

from __future__ import annotations

import functools
import http.client
import http.server
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from tests.store_helpers import (
    db_path,
    read_isin,
    read_positions,
    write_cache,
    write_isin,
    write_positions,
    write_users,
)

from visual.web.backend.constituents import (
    _render_row,
    assets_portfolio_name,
    add_constituent,
    delete_constituent,
    known_brokers,
    load_constituents,
    render_constituents_page,
    reorder_constituents,
    store_constituent_value,
    store_portfolio_name,
)
from visual.web.backend.serve import DashboardHandler

#: The user the fixtures know about (the assets store is keyed by user).
_USER = "default"
#: Sentinel for "the session cookie of this test"; ``None`` sends none.
_SESSION = object()

_ASSETS = {
    "cash_portfolio": [
        {"name": "Tagesgeld", "value": 100, "broker": "scalable", "ISIN": None},
        {
            "name": "<evil> & co",
            "shares": 80,
            "value": 10100,
            "broker": "oskar",
            "ISIN": "LU0290358497",
        },
    ],
    "equity_portfolio": [
        {
            "name": "Amundi Core",
            "shares": 220,
            "value": None,
            "broker": "scalable",
            "ISIN": "IE000BI8OT95",
        },
        {
            "name": "Trade Republic ETF",
            "shares": 10,
            "value": 500.5,
            "broker": "traderepublic",
            "ISIN": "IE00B4YBJ215",
        },
    ],
    "weird_bucket": [
        {"name": "Mystery", "shares": None, "value": None, "broker": "tf-bank", "ISIN": None}
    ],
}

_CACHE = {
    "IE000BI8OT95": {"price": 81.25},
    "IE00B4YBJ215": {"price": 99.5},
}


def _positions(db_file: Path, user: str = "default") -> dict:
    """The positions of one user, read back from the database."""
    return read_positions(db_file, user=user)


def _write_files(tmp: Path, *, user: str = "default") -> Path:
    """Seed the fixture portfolio and quotes; return the database path."""
    db_file = db_path(tmp)
    write_positions(db_file, _ASSETS, user=user)
    write_cache(db_file, _CACHE)
    return db_file


def _write_users(tmp: Path, users: dict[str, dict[str, str]] | None = None) -> Path:
    """The accounts that may log in (the users table, not the assets)."""
    db_file = db_path(tmp)
    rows = users if users is not None else {"default": {"password": ""}}
    write_users(
        db_file,
        {name: row.get("password", "") for name, row in rows.items()},
    )
    return db_file


def _login_cookie(
    port: int,
    user: str = _USER,
    incognito: bool = False,
    password: str = "",
) -> str:
    """Log in over HTTP; returns the session cookie (``asalloc_sid=...``).

    The cookie is the credential every protected route needs from now
    on: without it the server answers 302 (login page) or 404 (charts).
    """
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps(
            {"user": user, "password": password, "incognito": incognito}
        ).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        resp.read()
        set_cookie = resp.headers.get("Set-Cookie") or ""
    cookie = set_cookie.split(";", 1)[0].strip()
    if not cookie.startswith("asalloc_sid="):
        raise AssertionError(f"login set no session cookie: {set_cookie!r}")
    return cookie


class _StubUpdateProcess:
    """Test double for the spawned update worker.

    Runs the target in a thread so ``cli.update.main`` patches apply.
    ``terminate``/``kill`` only mark the call; real stopping comes from
    the cancel event, mirroring a graceful child shutdown.
    """

    def __init__(self, target, args) -> None:
        self._target = target
        self._args = args
        self._thread = threading.Thread(target=target, args=args, daemon=True)
        self.exitcode: int | None = None
        self.terminate_called = False
        self.kill_called = False

    def start(self) -> None:
        self._thread.start()

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def join(self, timeout: float | None = None) -> None:
        self._thread.join(timeout)
        if not self._thread.is_alive() and self.exitcode is None:
            self.exitcode = 0

    def terminate(self) -> None:
        self.terminate_called = True

    def kill(self) -> None:
        self.kill_called = True


_SPAWNED_STUBS: list[_StubUpdateProcess] = []


def _stub_spawn_update_process(target, args) -> _StubUpdateProcess:
    proc = _StubUpdateProcess(target, args)
    _SPAWNED_STUBS.append(proc)
    proc.start()
    return proc


class TestLoadConstituents(unittest.TestCase):
    def test_sections_in_canonical_order_with_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = _write_files(Path(tmp))
            sections = load_constituents(db_file)
        # Every canonical class is always listed (empty when the user
        # holds nothing there), extra buckets come last.
        self.assertEqual(
            [label for _, label, _ in sections],
            [
                "Equity",
                "Fixed Income",
                "Commodities / Inflation",
                "Cryptocurrencies",
                "Fixed Maturity",
                "Cash",
                "Annuities",
                "Real Estate Equity",
                "Private Equity",
                "Weird Bucket",
            ],
        )

    def test_full_label_mapping_and_order(self) -> None:
        buckets = {
            "pension_portfolio": [],
            "commodity_portfolio": [],
            "cash_portfolio": [],
            "bond_portfolio": [],
            "equity_portfolio": [],
            "fixed_maturity_bond_portfolio": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            db_file = db_path(tmp)
            write_positions(db_file, buckets)
            write_cache(db_file, {})
            sections = load_constituents(db_file)
        self.assertEqual(
            [label for _, label, _ in sections],
            [
                "Equity",
                "Fixed Income",
                "Commodities / Inflation",
                "Cryptocurrencies",
                "Fixed Maturity",
                "Cash",
                "Annuities",
                "Real Estate Equity",
                "Private Equity",
            ],
        )

    def test_row_fields_and_cache_price(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = _write_files(Path(tmp))
            sections = load_constituents(db_file)
        equity = dict((label, rows) for _, label, rows in sections)["Equity"]
        self.assertEqual(equity[0]["price"], 81.25)
        self.assertIsNone(equity[0]["value"])
        self.assertTrue(equity[0]["editable_shares"])
        self.assertEqual(equity[1]["price"], 99.5)
        cash = dict((label, rows) for _, label, rows in sections)["Cash"]
        self.assertIsNone(cash[0]["price"])
        # Editability follows the ISIN, not the broker: the Oskar row has
        # one, so its shares are editable...
        self.assertTrue(cash[1]["editable_shares"])
        self.assertTrue(cash[1]["editable_value"])
        # ...while the ISIN-less Tagesgeld row locks shares regardless of broker.
        self.assertFalse(cash[0]["editable_shares"])
        self.assertTrue(cash[0]["editable_value"])
        self.assertTrue(cash[0]["no_quote"])

    def test_real_estate_rows_expose_equity_value_and_debt(self) -> None:
        assets = {
            "real_estate_portfolio": [
                {
                    "name": "Home",
                    "value": 350000,
                    "debt": 200000,
                    "broker": "realestate",
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            db_file = db_path(tmp)
            write_positions(db_file, assets)
            write_cache(db_file, {})
            sections = load_constituents(db_file)
        row = dict((label, rows) for _, label, rows in sections)[
            "Real Estate Equity"
        ][0]
        self.assertEqual(row["value"], 350000.0)
        self.assertEqual(row["debt"], 200000.0)
        self.assertEqual(row["equity"], 150000.0)
        self.assertTrue(row["is_real_estate"])
        self.assertTrue(row["editable_value"])
        self.assertTrue(row["editable_debt"])
        self.assertFalse(row["editable_shares"])
        self.assertIsNone(row["isin"])
        self.assertIsNone(row["price"])

    def test_legacy_real_estate_rows_are_normalized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = db_path(tmp)
            write_positions(db_file, {})
            with sqlite3.connect(db_file) as conn:
                conn.execute(
                    "INSERT INTO user_positions "
                    "(username, bucket, position_idx, name, short_name, "
                    "isin, value, shares, broker, dmem, dmem_other, usavn) "
                    "VALUES ('default', 'real_estate_portfolio', 0, "
                    "'Old Home', 'OH', 'IE000BI8OT95', 350000, 12, "
                    "'scalable', NULL, 0.5, NULL)"
                )
                conn.commit()
            write_cache(db_file, {})
            sections = load_constituents(db_file)
        row = dict((label, rows) for _, label, rows in sections)[
            "Real Estate Equity"
        ][0]
        self.assertEqual(row["broker"], "realestate")
        self.assertIsNone(row["isin"])
        self.assertIsNone(row["shares"])
        self.assertIsNone(row["price"])
        self.assertEqual(row["value"], 350000.0)
        self.assertIsNone(row["debt"])
        self.assertEqual(row["equity"], 350000.0)
        self.assertTrue(row["no_quote"])
        self.assertTrue(row["is_real_estate"])

    def test_missing_cache_rows_mean_no_prices(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = db_path(tmp)
            write_positions(db_file, _ASSETS)
            sections = load_constituents(db_file)
        equity = dict((label, rows) for _, label, rows in sections)["Equity"]
        self.assertIsNone(equity[0]["price"])

    def test_a_database_without_portfolios_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # No portfolios at all is a misconfiguration, not an empty user.
            with self.assertRaises(RuntimeError):
                load_constituents(db_path(tmp))


class TestPortfolioNameField(unittest.TestCase):
    """The name of the portfolio, edited at the end of the page."""

    def _page(self, name: str = "Portfolio") -> str:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = _write_files(Path(tmp))
            sections = load_constituents(db_file)
        return render_constituents_page(sections, portfolio_name=name)

    def test_the_page_shows_the_name_at_the_end(self) -> None:
        page = self._page("My Portfolio")
        self.assertIn("<h2>Portfolio Name</h2>", page)
        self.assertIn('id="portfolio-name"', page)
        self.assertIn('value="My Portfolio"', page)
        # It comes after the last section.
        self.assertGreater(
            page.index("Portfolio Name"), page.index("<h2>Weird Bucket</h2>")
        )

    def test_the_stored_name_is_rendered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = _write_files(Path(tmp))
            self.assertEqual(assets_portfolio_name(db_file, "default"), "Portfolio")
            store_portfolio_name(db_file, "Renamed")
            self.assertEqual(assets_portfolio_name(db_file, "default"), "Renamed")
            sections = load_constituents(db_file)
            page = render_constituents_page(
                sections, portfolio_name=assets_portfolio_name(db_file, "default")
            )
        self.assertIn('value="Renamed"', page)

    def test_storing_the_name_persists_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = _write_files(Path(tmp))
            result = store_portfolio_name(db_file, "  My Portfolio  ")
            self.assertEqual(result, {"name": "My Portfolio"})
            self.assertEqual(
                assets_portfolio_name(db_file, "default"), "My Portfolio"
            )
            # The positions are untouched.
            self.assertIn("equity_portfolio", read_positions(db_file))

    def test_a_blank_name_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = _write_files(Path(tmp))
            before = (
                assets_portfolio_name(db_file, "default"),
                read_positions(db_file),
            )
            with self.assertRaises(ValueError):
                store_portfolio_name(db_file, "   ")
            self.assertEqual(
                (
                    assets_portfolio_name(db_file, "default"),
                    read_positions(db_file),
                ),
                before,
            )

    def test_the_route_stores_the_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = _write_files(Path(tmp))
            result = store_portfolio_name(db_file, "Renamed")
            self.assertEqual(result["name"], "Renamed")

    def test_the_field_is_left_aligned_and_twice_as_long(self) -> None:
        css = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "styles.css"
        ).read_text(encoding="utf-8")
        # A flex row: the label and the field share one line.
        self.assertIn("main section.portfolio-name {", css)
        self.assertIn("display: flex;", css)
        # The label drops the asset-class indent (no left margin).
        self.assertIn("main section.portfolio-name h2 {", css)
        # The field is twice as long as the 24rem it had.
        self.assertIn("input.cell-box.editable.portfolio-name-input {", css)
        self.assertIn("width: 24rem;", css)

    def test_the_frontend_posts_the_name(self) -> None:
        root = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
        )
        js = (root / "constituents.js").read_text(encoding="utf-8")
        self.assertIn("/api/constituents/name", js)
        self.assertIn("savePortfolioName", js)
        # A saved name stages an update, so Dashboard runs the lite one.
        self.assertIn("dirty = true", js)


class TestRenderConstituentsPage(unittest.TestCase):
    def _page(self) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = _write_files(Path(tmp))
            sections = load_constituents(db_file)
        return render_constituents_page(sections)

    def test_thin_rules_divide_sections(self) -> None:
        page = self._page()
        self.assertEqual(page.count('class="section-rule"'), 9)
        self.assertIn("<h2>Equity</h2>", page)
        self.assertIn("<h2>Weird Bucket</h2>", page)

    def test_tables_scroll_horizontally_on_small_screens(self) -> None:
        page = self._page()
        self.assertEqual(page.count('class="table-scroll"'), 10)
        css = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "styles.css"
        ).read_text(encoding="utf-8")
        self.assertIn("overflow-x: auto", css)
        self.assertIn(".table-scroll table", css)

    def test_cells_and_placeholders(self) -> None:
        page = self._page()
        self.assertIn("Amundi Core", page)
        # Editable shares for rows carrying an ISIN.
        self.assertIn('class="cell-box editable"', page)
        # Locked value and price boxes.
        self.assertIn('class="cell-box locked"', page)
        # Null value renders as an em-dash, never "None".
        self.assertIn("—", page)
        self.assertNotIn(">None<", page)

    def test_label_and_isin_columns(self) -> None:
        assets = {
            "equity_portfolio": [
                {
                    "name": "Amundi Core",
                    "short_name": "Amundi",
                    "shares": 220,
                    "value": None,
                    "broker": "scalable",
                    "ISIN": "IE000BI8OT95",
                },
                {
                    "name": "<evil> & co",
                    "short_name": None,
                    "shares": 10,
                    "value": 500.5,
                    "broker": "traderepublic",
                    "ISIN": "IE00B4YBJ215",
                },
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            db_file = db_path(tmp)
            write_positions(db_file, assets)
            write_cache(db_file, {})
            sections = load_constituents(db_file)
        equity = dict((label, rows) for _, label, rows in sections)["Equity"]
        self.assertEqual(equity[0]["short_name"], "Amundi")
        self.assertEqual(equity[0]["isin"], "IE000BI8OT95")
        page = render_constituents_page(sections)
        self.assertIn(
            '<th class="grip-head" aria-hidden="true"></th>'
            "<th>Name</th><th>Group</th><th>ISIN</th>"
            "<th>Value</th><th>Shares</th><th>Price</th><th>Broker</th>"
            '<th class="trash-head" aria-hidden="true"></th>',
            page,
        )
        # Label maps short_name into an always-editable box...
        self.assertIn(
            '<input class="cell-box editable text" value="Amundi" '
            'data-field="short_name"',
            page,
        )
        # ...missing short_name renders as an empty box, never "None".
        self.assertIn('value="" data-field="short_name"', page)
        # Boxes cap accepted characters (Name is plain text, not a box).
        short_name_tag = page.split('data-field="short_name"')[1].split("/>")[0]
        self.assertIn('maxlength="32"', short_name_tag)
        shares_tag = page.split('data-field="shares"')[1].split("/>")[0]
        self.assertIn('maxlength="16"', shares_tag)
        # ISIN renders as plain text like Name, never a box or an input.
        self.assertIn("<td>IE000BI8OT95</td>", page)
        self.assertNotIn('data-field="ISIN"', page)
        # Evil names stay escaped in both name and label cells.
        self.assertIn("&lt;evil&gt; &amp; co", page)
        self.assertNotIn("<evil>", page)

    def test_real_estate_section_uses_equity_value_debt_columns(self) -> None:
        assets = {
            "real_estate_portfolio": [
                {
                    "name": "Home",
                    "short_name": "H",
                    "value": 350000,
                    "debt": 200000,
                    "broker": "realestate",
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            db_file = db_path(tmp)
            write_positions(db_file, assets)
            write_cache(db_file, {})
            page = render_constituents_page(load_constituents(db_file))
        self.assertIn(
            "<th>Equity</th><th>Value</th><th>Debt</th>", page
        )
        # Equity is read-only; home value and debt stay editable.
        self.assertIn(
            '<span class="cell-box locked" data-field="equity">150000.00</span>',
            page,
        )
        self.assertIn('data-field="value"', page)
        self.assertIn('data-field="debt"', page)
        self.assertNotIn('data-field="shares"', page)
        self.assertNotIn('data-field="price"', page)
        self.assertIn("<td>—</td>", page)
        self.assertIn("icons/realestate.svg", page)

    def test_rows_carry_grip_and_position(self) -> None:
        page = self._page()
        # One grip cell per body row (5 rows across the fixture buckets).
        self.assertEqual(page.count('<td class="grip-cell">'), 5)
        self.assertIn(
            '<span class="grip" title="Drag to reorder" aria-hidden="true">≡</span>',
            page,
        )
        # Rows expose their address for the drag permutation.
        self.assertIn(
            '<tr data-bucket="equity_portfolio" data-index="0">', page
        )
        self.assertIn(
            '<tr data-bucket="cash_portfolio" data-index="1">', page
        )
        # One trash button per body row, addressed like the inputs.
        self.assertEqual(page.count('<td class="trash-cell">'), 5)
        self.assertIn(
            '<button type="button" class="trash" '
            'data-bucket="equity_portfolio" data-index="0"',
            page,
        )
        self.assertIn('aria-label="Delete Amundi Core"', page)
        css = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "styles.css"
        ).read_text(encoding="utf-8")
        self.assertIn("th:nth-child(8),", css)
        self.assertIn(".grip {", css)
        self.assertIn("touch-action: none", css)

    def test_sections_offer_add_row_button(self) -> None:
        page = self._page()
        # One + button per section: the nine canonical classes plus the
        # fixture's extra bucket.
        self.assertEqual(page.count('class="add-row"'), 10)
        self.assertIn(
            '<button type="button" class="add" data-bucket="equity_portfolio"',
            page,
        )
        self.assertIn(
            '<button type="button" class="add" data-bucket="cash_portfolio"',
            page,
        )
        self.assertIn(
            '<button type="button" class="add" data-bucket="crypto_portfolio"',
            page,
        )
        # No draft rows in server-rendered HTML; JS builds them on demand.
        self.assertNotIn("tr.draft", page)
        self.assertNotIn("broker-select", page)
        css = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "styles.css"
        ).read_text(encoding="utf-8")
        self.assertIn(".add-row", css)
        self.assertIn("tr.draft td", css)
        self.assertIn("select.broker-select", css)
        self.assertIn("input.cell-box.editable:disabled", css)
        self.assertIn("input.cell-box.draft-isin", css)

    def test_shares_locked_only_without_isin(self) -> None:
        page = self._page()
        self.assertNotIn('data-field="shares" readonly', page)
        # The Oskar row carries an ISIN, so the broker does not lock its
        # shares: they render as an editable input like any ISIN row.
        self.assertIn(
            '<input class="cell-box editable" value="80.00" '
            'data-field="shares"',
            page,
        )
        # Rows without an ISIN lock shares as "-" instead.
        self.assertIn(
            '<span class="cell-box locked" data-field="shares">-</span>', page
        )

    def test_cashlike_rows_show_dashes(self) -> None:
        page = self._page()
        # Tagesgeld (scalable broker): locked "-" for shares and price...
        self.assertIn(
            '<span class="cell-box locked" data-field="shares">-</span>', page
        )
        self.assertIn(
            '<span class="cell-box locked" data-field="price">-</span>', page
        )
        # ...while its value cell is editable with the booked amount.
        self.assertIn(
            '<input class="cell-box editable" value="100.00" data-field="value"',
            page,
        )

    def test_pension_rows_show_dashes(self) -> None:
        # Annuities carry no ISIN, so shares/price lock as "-"; the bucket
        # itself plays no role in the rule.
        assets = {
            "pension_portfolio": [
                {
                    "name": "bAV",
                    "shares": 10,
                    "value": 5000,
                    "broker": "scalable",
                    "ISIN": None,
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            db_file = db_path(tmp)
            write_positions(db_file, assets)
            write_cache(db_file, {})
            sections = load_constituents(db_file)
        self.assertEqual(
            [label for _, label, _ in sections],
            [
                "Equity",
                "Fixed Income",
                "Commodities / Inflation",
                "Cryptocurrencies",
                "Fixed Maturity",
                "Cash",
                "Annuities",
                "Real Estate Equity",
                "Private Equity",
            ],
        )
        row = dict((label, rows) for _, label, rows in sections)["Annuities"][0]
        self.assertFalse(row["editable_shares"])
        self.assertTrue(row["no_quote"])
        page = render_constituents_page(sections)
        self.assertIn(
            '<span class="cell-box locked" data-field="shares">-</span>', page
        )
        self.assertIn(
            '<span class="cell-box locked" data-field="price">-</span>', page
        )
        # Value stays editable with the booked amount.
        self.assertIn(
            '<input class="cell-box editable" value="5000.00" data-field="value"',
            page,
        )

    def test_broker_does_not_affect_editability(self) -> None:
        # check24 rows carrying an ISIN behave like any other ISIN row, in
        # every bucket: editable shares and value, locked quoted price.
        assets = {
            "fixed_maturity_bond_portfolio": [
                {
                    "name": "Check Bond",
                    "shares": 7,
                    "value": 700,
                    "broker": "check24",
                    "ISIN": "IE00Y",
                }
            ],
            "equity_portfolio": [
                {
                    "name": "Check ETF",
                    "shares": 7,
                    "value": 700,
                    "broker": "check24",
                    "ISIN": "IE00Y",
                }
            ],
        }
        cache = {"IE00Y": {"price": 10.0}}
        with tempfile.TemporaryDirectory() as tmp:
            db_file = db_path(tmp)
            write_positions(db_file, assets)
            write_cache(db_file, cache)
            sections = load_constituents(db_file)
        by_label = dict((label, rows) for _, label, rows in sections)
        self.assertTrue(by_label["Fixed Maturity"][0]["editable_shares"])
        self.assertTrue(by_label["Equity"][0]["editable_shares"])
        self.assertFalse(by_label["Fixed Maturity"][0]["no_quote"])
        self.assertFalse(by_label["Equity"][0]["no_quote"])
        page = render_constituents_page(sections)
        self.assertEqual(
            page.count(
                '<input class="cell-box editable" value="7.00" data-field="shares"'
            ),
            2,
        )
        self.assertEqual(
            page.count('<span class="cell-box locked" data-field="price">10.00</span>'),
            2,
        )
        # Value stays editable with the booked amount.
        self.assertEqual(
            page.count(
                '<input class="cell-box editable" value="700.00" data-field="value"'
            ),
            2,
        )

    def test_broker_marks_and_escaping(self) -> None:
        page = self._page()
        self.assertIn('src="icons/scalable.png"', page)
        self.assertIn('src="icons/oskar.png"', page)
        self.assertIn('src="icons/traderepublic.png"', page)
        # Unknown brokers keep the SVG fallback mark.
        self.assertIn("<svg", page)
        self.assertIn("&lt;evil&gt; &amp; co", page)
        self.assertNotIn("<evil>", page)

    def test_page_uses_dashboard_favicon(self) -> None:
        page = self._page()
        self.assertIn(
            '<link rel="icon" type="image/png" href="favicon.png" />', page
        )

    def test_overview_button_top_right(self) -> None:
        page = self._page()
        self.assertIn('<div class="nav-buttons">', page)
        self.assertIn(
            '<a id="overview-link" class="nav-button" href="/dashboard">Dashboard</a>',
            page,
        )
        self.assertIn('id="update-status"', page)

    def test_overview_button_holds_incognito_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = _write_files(Path(tmp))
            sections = load_constituents(db_file)
        self.assertIn(
            '<a id="overview-link" class="nav-button" href="/dashboard">Dashboard</a>',
            render_constituents_page(sections),
        )
        self.assertIn(
            '<a id="overview-link" class="nav-button" '
            'href="/dashboard?incognito=true">Dashboard</a>',
            render_constituents_page(sections, incognito=True),
        )

    def test_constituents_has_incognito_button_left_of_dashboard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = _write_files(Path(tmp))
            sections = load_constituents(db_file)
        plain = render_constituents_page(sections)
        veiled = render_constituents_page(sections, incognito=True)
        for page in (plain, veiled):
            incognito_pos = page.index('id="incognito-link"')
            overview_pos = page.index('id="overview-link"')
            self.assertLess(incognito_pos, overview_pos)
            self.assertIn('class="incognito-glyph"', page)
        self.assertIn('href="/constituents?incognito=true"', plain)
        self.assertIn('aria-pressed="true"', veiled)
        self.assertIn('href="/constituents"', veiled)

    def test_incognito_blur_is_frontend_only(self) -> None:
        root = Path(__file__).resolve().parent.parent / "visual" / "web" / "frontend"
        app_js = (root / "app.js").read_text(encoding="utf-8")
        # Euro figures are wrapped in blur-able spans; labels, pcts, and
        # card titles never get the class.
        self.assertIn('"euro"', app_js)
        self.assertIn("appendFigureSpans", app_js)
        dashboard_js = (root / "dashboard.js").read_text(encoding="utf-8")
        # Instant toggle: no reload, state via replaceState + body class.
        self.assertIn("replaceState", dashboard_js)
        self.assertIn('classList.toggle("incognito"', dashboard_js)
        self.assertIn("applyIncognitoState", dashboard_js)
        constituents_js = (root / "constituents.js").read_text(encoding="utf-8")
        self.assertIn("replaceState", constituents_js)
        self.assertIn('classList.toggle("incognito"', constituents_js)
        self.assertIn("wireIncognitoToggle", constituents_js)
        css = (root / "styles.css").read_text(encoding="utf-8")
        self.assertIn("body.incognito .euro", css)
        self.assertIn("blur(", css)
        self.assertIn('input[data-field="value"]', css)
        self.assertIn('input[data-field="shares"]', css)
        self.assertIn('span.cell-box.locked[data-field="value"]', css)
        self.assertIn('span.cell-box.locked[data-field="shares"]', css)
        # Price figures are never blurred.
        self.assertNotIn('data-field="price"', css)

    def test_touch_devices_get_no_sticky_hover(self) -> None:
        css = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "styles.css"
        ).read_text(encoding="utf-8")
        # Touch browsers keep :hover stuck on the tapped element, so the
        # hover contour must only exist where hovering exists. The
        # pressed look (aria-pressed) is separate and untouched.
        self.assertIn("-webkit-tap-highlight-color", css)
        self.assertIn('[aria-pressed="true"]', css)
        # Structural check: every nav-button :hover rule must live inside a
        # "@media (hover: hover)" block, whatever the order of the blocks.
        stack: list[bool] = []  # per open block: is it a hover media query?
        i = 0
        while i < len(css):
            if css.startswith("@media", i):
                brace = css.index("{", i)
                stack.append(css[i:brace].startswith("@media (hover: hover)"))
                i = brace + 1
                continue
            if css[i] == "{":
                selector = css[css.rfind("}", 0, i) + 1 : i]
                if ":hover" in selector and ".nav-button" in selector:
                    self.assertTrue(
                        any(stack),
                        f"hover rule outside a hover media query: {selector.strip()[-80:]}",
                    )
                stack.append(False)
                i += 1
                continue
            if css[i] == "}":
                if stack:
                    stack.pop()
                i += 1
                continue
            i += 1
        # The rules must still exist at all.
        self.assertIn(".nav-button:hover", css)
        self.assertIn(".nav-button.icon-button:hover .sync-glyph", css)
        self.assertIn(".nav-button.icon-button:hover .incognito-glyph", css)

    def test_view_switcher_swaps_without_reload(self) -> None:
        root = Path(__file__).resolve().parent.parent / "visual" / "web" / "frontend"
        self.assertTrue((root / "switcher.js").is_file())
        switcher = (root / "switcher.js").read_text(encoding="utf-8")
        # Single-document hash routing: view state in #constituents, no
        # document reload on the hot path, classic navigation fallback.
        self.assertIn("__switchView", switcher)
        self.assertIn("body.innerHTML", switcher)
        self.assertIn("hashchange", switcher)
        self.assertIn("#constituents", switcher)
        self.assertIn("window.location.href", switcher)
        # Fresh loads boot the dashboard and strip any hash; the
        # incognito query (backend-tracked) is never touched by this.
        self.assertIn("replaceState", switcher)
        self.assertIn("location.hash", switcher)
        # Freshness: dashboard verifies on show, constituents revalidates
        # in background without clobbering drafts or focused inputs.
        self.assertIn("__dashboardShow", switcher)
        self.assertIn("__constituentsRevalidate", switcher)
        self.assertIn("tr.draft", switcher)
        self.assertIn("activeElement", switcher)
        # Rapid clicks can't apply views out of order.
        self.assertIn("navSeq", switcher)
        # Stash is keyed explicitly (hash already names the new view when
        # hashchange fires), never by "current view".
        self.assertIn("stashLeaving", switcher)
        self.assertIn("otherView", switcher)
        # Cached entries are validated before painting or stashing, so a
        # poisoned entry can never flash the wrong view.
        self.assertIn("entryMatchesView", switcher)
        self.assertIn('id="overview-link"', switcher)
        self.assertIn('id="gallery"', switcher)
        # A swallowed hashchange still lands: setting the hash arms a
        # one-shot forced show guarded by the live DOM.
        self.assertIn("Safety net", switcher)
        # Manual #constituents entries are honored, reloads default to
        # the dashboard view (Navigation Timing API with safe fallback).
        self.assertIn("getEntriesByType", switcher)
        self.assertIn("wasReload", switcher)
        # Toggles preserve the view hash when rewriting the query.
        dashboard_js = (root / "dashboard.js").read_text(encoding="utf-8")
        self.assertIn("window.location.hash", dashboard_js)
        constituents_js = (root / "constituents.js").read_text(encoding="utf-8")
        self.assertIn("window.location.hash", constituents_js)
        # Transient UI state is reset before a view is stashed: a visible
        # overlay or busy flag would otherwise linger after the round trip.
        const_fn = constituents_js.split("async function refreshAndGo")[1].split(
            "function initConstituents"
        )[0]
        success = const_fn.split("dirty = false;")[1].split("} catch")[0]
        self.assertIn("setOverlay(false)", success)
        self.assertIn('link.dataset.busy = ""', success)
        self.assertIn("setOverlay(false)", constituents_js.split("function initConstituents")[1])
        cancel_fn = dashboard_js.split("async function cancelAndEdit")[1].split(
            "function initDashboard"
        )[0]
        self.assertIn("startedHere = false", cancel_fn)
        self.assertIn('setStatus("")', cancel_fn)
        # Both pages load all scripts; each boots behind its own marker.
        index = (root / "index.html").read_text(encoding="utf-8")
        for tag in (
            '<script src="app.js"></script>',
            '<script src="dashboard.js"></script>',
            '<script src="constituents.js"></script>',
            '<script src="switcher.js"></script>',
        ):
            self.assertIn(tag, index)
        with tempfile.TemporaryDirectory() as tmp:
            db_file = _write_files(Path(tmp))
            sections = load_constituents(db_file)
        page = render_constituents_page(sections)
        for tag in (
            '<script src="app.js"></script>',
            '<script src="dashboard.js"></script>',
            '<script src="constituents.js"></script>',
            '<script src="switcher.js"></script>',
        ):
            self.assertIn(tag, page)
        app_js = (root / "app.js").read_text(encoding="utf-8")
        self.assertIn("__dashboardShow", app_js)
        self.assertIn("galleryEl()", app_js)
        self.assertNotIn("const GALLERY =", app_js)
        # Footer stamp is idempotent: versionText strips a previous
        # "Last updated" suffix instead of stacking it every poll.
        self.assertIn("Last updated:", app_js)
        self.assertNotIn("dataset.wired", app_js)
        dashboard_js = (root / "dashboard.js").read_text(encoding="utf-8")
        self.assertIn("__dashboardInit", dashboard_js)
        self.assertIn("__switchView", dashboard_js)
        self.assertIn("sync-link", dashboard_js)
        constituents_js = (root / "constituents.js").read_text(encoding="utf-8")
        self.assertIn("__constituentsInit", constituents_js)
        self.assertIn("__switchView", constituents_js)
        self.assertIn("overview-link", constituents_js)
        # Bind guards are identity-based: dataset markers would serialize
        # into the cached view HTML and leave restored nodes unbound
        # (clicks falling through to full reloads after one round trip).
        for js in (dashboard_js, constituents_js):
            self.assertIn("WeakSet", js)
            self.assertNotIn("dataset.wired", js)

    def test_instant_switch_prefetch_and_snapshot(self) -> None:
        root = Path(__file__).resolve().parent.parent / "visual" / "web" / "frontend"
        app_js = (root / "app.js").read_text(encoding="utf-8")
        # Raw chart payloads load in parallel, not one await per file.
        self.assertIn("Promise.all", app_js)
        self.assertNotIn("for (const file of files)", app_js)
        # Gallery snapshot paints instantly, then verifies in background.
        self.assertIn("sessionStorage", app_js)
        self.assertIn("restoreSnapshot", app_js)
        self.assertIn("saveSnapshot", app_js)
        self.assertIn("lastSignature", app_js)
        # Idle prefetch of the constituents document (default cache mode).
        self.assertIn("prefetch-constituents", app_js)
        self.assertIn("requestIdleCallback", app_js)
        dashboard_js = (root / "dashboard.js").read_text(encoding="utf-8")
        # Edit leaves without awaiting the cancel; keepalive delivers it.
        self.assertIn("keepalive", dashboard_js)
        self.assertNotIn('await fetch("/api/cancel"', dashboard_js)
        # Toggle keeps the prefetched URL on the current state.
        self.assertIn("prefetch-constituents", dashboard_js)
        constituents_js = (root / "constituents.js").read_text(encoding="utf-8")
        self.assertIn("prefetch-dashboard", constituents_js)
        self.assertIn("requestIdleCallback", constituents_js)

    def test_blocking_update_overlay(self) -> None:
        page = self._page()
        self.assertIn('id="update-overlay" class="overlay" hidden', page)
        self.assertIn("Updating charts…", page)
        css = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "styles.css"
        ).read_text(encoding="utf-8")
        self.assertIn(".overlay {", css)
        self.assertIn("position: fixed", css)
        self.assertIn(".overlay[hidden]", css)

    def test_frontend_asks_the_server_for_the_session_user(self) -> None:
        root = Path(__file__).resolve().parent.parent / "visual" / "web" / "frontend"
        app_js = (root / "app.js").read_text(encoding="utf-8")
        # The user comes from the server session now; there is no
        # ?user= parameter and no client-side user switch any more.
        self.assertNotIn("currentUser", app_js)
        self.assertNotIn("dataUrl", app_js)
        # The shared query helper keeps the incognito state alive...
        self.assertIn("urlWithParams", app_js)
        # ...and the session user is fetched from the server.
        self.assertIn("fetchSessionUser", app_js)
        self.assertIn("api/session", app_js)
        # The chart files live in the session user's directory, so the
        # data URLs carry no user parameter.
        self.assertIn('fetch("data/"', app_js)

    def test_dashboard_shows_the_logged_in_user(self) -> None:
        root = Path(__file__).resolve().parent.parent / "visual" / "web" / "frontend"
        index = (root / "index.html").read_text(encoding="utf-8")
        # The user sits left of the nav buttons.
        self.assertIn('id="session-user"', index)
        self.assertLess(
            index.index('id="session-user"'), index.index('class="nav-buttons"')
        )
        dashboard_js = (root / "dashboard.js").read_text(encoding="utf-8")
        # The name comes from the server session.
        self.assertIn("showSessionUser", dashboard_js)
        self.assertIn("fetchSessionUser", dashboard_js)
        self.assertIn('getElementById("session-user")', dashboard_js)
        css = (root / "styles.css").read_text(encoding="utf-8")
        self.assertIn(".session-user {", css)

    def test_login_page_has_the_reset_password_flow(self) -> None:
        root = Path(__file__).resolve().parent.parent / "visual" / "web" / "frontend"
        login_html = (root / "login.html").read_text(encoding="utf-8")
        # The reset link sits under the password box...
        self.assertIn('id="reset-password-link"', login_html)
        self.assertIn(">Reset password</a>", login_html)
        self.assertGreater(
            login_html.index('id="reset-password-link"'),
            login_html.index('id="login-password"'),
        )
        # ...and the third box (the new password) is there, hidden.
        self.assertIn('id="login-new-password"', login_html)
        self.assertIn('id="login-new-password-label"', login_html)
        self.assertIn(">New Password</label>", login_html)
        # A visible note reports a successful reset.
        self.assertIn('id="login-message"', login_html)
        login_js = (root / "login.js").read_text(encoding="utf-8")
        # The two shapes of the form, described in one place.
        self.assertIn("MODES", login_js)
        self.assertIn('login: {', login_js)
        self.assertIn('reset: {', login_js)
        self.assertIn('label: "Old Password"', login_js)
        self.assertIn('label: "New Password"', login_js)
        self.assertIn('submit: "Reset"', login_js)
        self.assertIn('submit: "Log In"', login_js)
        # The mode switch drives the labels, the button and the toggle.
        self.assertIn("applyMode", login_js)
        self.assertIn('getElementById("login-toggle")', login_js)
        # The reset posts to its own endpoint.
        self.assertIn("/api/reset-password", login_js)
        self.assertIn("old_password", login_js)
        self.assertIn("new_password", login_js)

    def test_dashboard_has_a_logout_button(self) -> None:
        root = Path(__file__).resolve().parent.parent / "visual" / "web" / "frontend"
        index = (root / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="logout-link"', index)
        self.assertIn(">Logout</button>", index)
        dashboard_js = (root / "dashboard.js").read_text(encoding="utf-8")
        # The button drops the server session and leaves for the login page.
        self.assertIn("/api/logout", dashboard_js)
        self.assertIn('getElementById("logout-link")', dashboard_js)

    def test_login_page_has_the_login_form(self) -> None:
        root = Path(__file__).resolve().parent.parent / "visual" / "web" / "frontend"
        login_html = (root / "login.html").read_text(encoding="utf-8")
        # Title, user field, submit button...
        self.assertIn("<title>Asset Allocation</title>", login_html)
        self.assertIn(">User</label>", login_html)
        self.assertIn('id="login-user"', login_html)
        self.assertIn(">Log In</button>", login_html)
        # ...and the password field right below the user one.
        self.assertIn(">Password</label>", login_html)
        self.assertIn('id="login-password"', login_html)
        self.assertIn('type="password"', login_html)
        self.assertGreater(
            login_html.index('id="login-password"'),
            login_html.index('id="login-user"'),
        )
        # ...the incognito toggle and its ON/OFF read-out. Incognito
        # starts engaged, so the read-out is ON before any click.
        self.assertIn('id="incognito-link"', login_html)
        self.assertIn('aria-pressed="true"', login_html)
        self.assertIn('id="incognito-state"', login_html)
        self.assertIn(">ON</span>", login_html)
        # The dashboard's bottom banner, minus the "Updated at ..." part.
        self.assertIn('class="site-footer"', login_html)
        self.assertIn("asalloc v__ASALLOC_VERSION__", login_html)
        self.assertIn("__ASALLOC_REPO_URL__", login_html)
        self.assertNotIn("Last updated", login_html)
        login_js = (root / "login.js").read_text(encoding="utf-8")
        self.assertIn("/api/login", login_js)
        self.assertIn('"ON"', login_js)
        self.assertIn('"OFF"', login_js)
        # Incognito starts engaged.
        self.assertIn("incognito: true", login_js)
        # A failed login highlights the fields (outline + one-shot flare)
        # instead of showing a banner.
        self.assertIn("login-error", login_js)
        self.assertIn("login-flare", login_js)
        self.assertIn("clearFieldError", login_js)
        # Both boxes are marked, and the password travels with the login.
        self.assertIn("loginFields", login_js)
        self.assertIn('getElementById("login-password")', login_js)
        self.assertIn("password: password", login_js)
        css = (root / "styles.css").read_text(encoding="utf-8")
        self.assertIn(".login-body", css)
        self.assertIn(".login-form", css)
        self.assertIn(".login-input.login-error", css)
        self.assertIn(".login-input.login-flare", css)
        self.assertIn(".sr-only", css)

    def test_button_labels_match_the_anchor_font_size(self) -> None:
        # "Log In" and "Logout" are <button>s, "Edit" an <a>: the button
        # reset must not override .nav-button's font-size (a "font: inherit"
        # shorthand would reset it to the inherited size).
        root = Path(__file__).resolve().parent.parent / "visual" / "web" / "frontend"
        css = (root / "styles.css").read_text(encoding="utf-8")
        self.assertIn("button.nav-button", css)
        button_rule = css.split("button.nav-button {", 1)[1].split("}", 1)[0]
        self.assertNotIn("font:", button_rule)
        nav_rule = css.split(".nav-button {", 1)[1].split("}", 1)[0]
        self.assertIn("font-size:", nav_rule)
        # Both take the size from the same custom property, so they cannot
        # drift apart.
        self.assertIn("--nav-font-size", nav_rule)
        self.assertIn("var(--nav-font-size)", button_rule)

    def test_button_reset_is_not_trapped_in_a_media_query(self) -> None:
        # The button reset once sat inside "@media (hover: hover)", so
        # touch devices (no hover support) kept the UA button font and
        # rendered "Log In" / "Logout" bigger than "Edit".
        root = Path(__file__).resolve().parent.parent / "visual" / "web" / "frontend"
        css = (root / "styles.css").read_text(encoding="utf-8")
        media_depth = 0
        rule = ""
        i = 0
        while i < len(css):
            char = css[i]
            if css.startswith("@media", i):
                media_depth += 1
                i += 6
                continue
            if char == "{":
                rule = css[max(0, i - 40) : i]
                if "button.nav-button" in rule:
                    self.assertEqual(
                        media_depth,
                        0,
                        "button.nav-button is inside a media query: touch "
                        "devices would fall back to the UA button font",
                    )
                i += 1
                continue
            if char == "}":
                media_depth = max(0, media_depth - 1)
            i += 1
        # The stylesheet must still be balanced.
        self.assertEqual(css.count("{"), css.count("}"))

    def test_buttons_and_anchors_share_text_alignment(self) -> None:
        # "Log In", "Logout" and "Edit" must place their label the same
        # way inside the pill: a native button centres its content while
        # the anchor sits on the text baseline, so the reset pins the
        # anchor's behaviour (no native appearance, baseline alignment,
        # centred text) for the buttons.
        root = Path(__file__).resolve().parent.parent / "visual" / "web" / "frontend"
        css = (root / "styles.css").read_text(encoding="utf-8")

        def rule_with(needle: str) -> str:
            """The CSS block containing *needle* (the first one)."""
            index = css.index(needle)
            start = css.rindex("{", 0, index)
            end = css.index("}", index)
            return css[start:end]

        button_rule = rule_with("button.nav-button {")
        nav_rule = rule_with("--nav-font-size: 0.85rem")
        # Anchors and buttons must be the same box type: an <a> lays its
        # text out on the text baseline while a <button> centres it in
        # the UA box, so mixing them puts the labels at different
        # heights. Both are inline-flex with centred content.
        for rule, name in ((button_rule, "button"), (nav_rule, "anchor")):
            for expected in (
                "display: inline-flex",
                "align-items: center",
                "justify-content: center",
                "text-align: center",
            ):
                self.assertIn(expected, rule, f"{name}: {expected}")
        # The button must not fall back to the native widget.
        self.assertIn("appearance: none", button_rule)
        # Both take the size from the same custom property, so they cannot
        # drift apart.
        self.assertIn("font-size: var(--nav-font-size)", nav_rule)
        self.assertIn("font-size: var(--nav-font-size)", button_rule)
        # The iOS tap flash must stay suppressed.
        self.assertIn("-webkit-tap-highlight-color", nav_rule)

    def test_dashboard_has_sync_prices_button(self) -> None:
        index = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "index.html"
        ).read_text(encoding="utf-8")
        self.assertIn('id="sync-link"', index)
        self.assertIn('aria-label="Sync Prices"', index)
        self.assertIn('class="sync-glyph"', index)
        self.assertTrue(
            (
                Path(__file__).resolve().parent.parent
                / "visual"
                / "web"
                / "frontend"
                / "icons"
                / "sync.svg"
            ).is_file()
        )
        css = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "styles.css"
        ).read_text(encoding="utf-8")
        self.assertIn(".nav-button.icon-button", css)
        # The glyph reuses the asset as a mask so it matches the Edit
        # button text color, tinting gold only on hover.
        self.assertIn('url("icons/sync.svg")', css)
        self.assertIn(".nav-button.icon-button:hover .sync-glyph", css)
        self.assertIn('<script src="dashboard.js"></script>', index)

    def test_dashboard_edit_link_cancels_then_navigates(self) -> None:
        index = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "index.html"
        ).read_text(encoding="utf-8")
        self.assertIn('id="edit-link"', index)
        dashboard_js = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "dashboard.js"
        ).read_text(encoding="utf-8")
        self.assertIn("/api/cancel", dashboard_js)
        self.assertIn("/constituents", dashboard_js)
        # Edit navigates via the link href (which carries ?incognito=true
        # when active) instead of a hardcoded path.
        self.assertIn('getAttribute("href")', dashboard_js)
        dashboard_js = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "dashboard.js"
        ).read_text(encoding="utf-8")
        self.assertIn("mode:", dashboard_js)
        self.assertIn('"fat"', dashboard_js)
        self.assertIn("/api/update", dashboard_js)

    def test_editable_inputs_carry_identity_and_baseline(self) -> None:
        page = self._page()
        self.assertIn('data-bucket="equity_portfolio"', page)
        self.assertIn('data-index="0"', page)
        self.assertIn('data-field="shares"', page)
        self.assertIn('data-original="220.00"', page)
        self.assertIn('<script src="constituents.js"></script>', page)

    def test_overview_only_updates_when_dirty(self) -> None:
        js = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "constituents.js"
        ).read_text(encoding="utf-8")
        # A successful save stages an update...
        self.assertIn("let dirty = false", js)
        self.assertIn("dirty = true", js)
        # ...while a clean Overview navigates straight to the dashboard.
        self.assertIn("if (!dirty)", js)
        self.assertIn("window.location.href = target", js)
        # Shares/value edits, short_name edits, deletes, adds, and the
        # portfolio name stage an update: one dirty flag in the
        # pair-refresh path, one in the short_name path, one in the delete
        # flow, one in the add flow plus one for its relocated-row branch,
        # one for the portfolio name. Reorders persist silently.
        self.assertEqual(js.count("dirty = true"), 6)
        # In the pair-refresh path (shares/value), dirty is set after refreshPair.
        pair_refresh = js.split("const updated = refreshPair(input, data);")[1].split(
            "if (data && data.recomputed === false)"
        )[0]
        self.assertIn("dirty = true", pair_refresh)
        delete_flow = js.split("async function deleteRow")[1].split(
            "document.addEventListener("
        )[0]
        self.assertIn("dirty = true", delete_flow)
        add_flow = js.split("async function confirmDraft")[1].split(
            "document.addEventListener("
        )[0]
        self.assertIn("dirty = true", add_flow)
        self.assertIn("data.needs_full_update", add_flow)
        self.assertIn("fullUpdateNeeded = true", add_flow)
        # A missing geo/sector cache stages the fat update instead.
        refresh_flow = js.split("async function refreshAndGo")[1].split(
            "function initConstituents"
        )[0]
        self.assertIn("if (fullUpdateNeeded)", refresh_flow)
        self.assertIn('JSON.stringify({ mode: "fat" })', refresh_flow)
        self.assertIn("fullUpdateNeeded = false", refresh_flow)
        persist = js.split("async function persistOrder")[1].split(
            "document.addEventListener("
        )[0]
        self.assertNotIn("dirty", persist)
        label_flow = js.split('field === "short_name"')[1].split(
            "const updated = refreshPair"
        )[0]
        self.assertIn("dirty = true", label_flow)

    def test_rows_drag_to_reorder_and_persist(self) -> None:
        js = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "constituents.js"
        ).read_text(encoding="utf-8")
        # Handle-initiated Pointer Events drag, same-tbody drops only...
        self.assertIn('closest(".grip")', js)
        self.assertIn("setPointerCapture", js)
        self.assertIn("pointercancel", js)
        self.assertIn("/api/constituents/order", js)
        # ...with index rewrite after persist and DOM revert on failure.
        self.assertIn('querySelectorAll("input[data-index]")', js)
        self.assertIn("Reorder failed: ", js)
        # Trash buttons delete via their own endpoint and stage an update.
        self.assertIn('closest("button.trash")', js)
        self.assertIn("async function deleteRow", js)
        self.assertIn("/api/constituents/delete", js)
        self.assertIn("Delete failed: ", js)
        # Draft rows: broker catalog, ISIN check unlocking shares, OK persist.
        self.assertIn("button.add", js)
        self.assertIn("button.ok", js)
        self.assertIn("select.broker-select", js)
        self.assertIn("tr.draft", js)
        self.assertIn("/api/constituents/brokers", js)
        self.assertIn("/api/constituents/check-isin", js)
        self.assertIn("/api/constituents/add", js)
        self.assertIn("Add failed: ", js)
        # Draft value/price cells show the Euro unit like finalized rows.
        self.assertIn("unitSpan", js)
        # A recognized ISIN fills a blank name and any cached price, while
        # stale responses for an edited ISIN are ignored.
        self.assertIn("function setDraftPrice", js)
        self.assertIn("draft-price-cell", js)
        self.assertIn("data.name", js)
        self.assertIn("data.price", js)
        self.assertIn("isinInput.value.trim().toUpperCase()", js)
        # Draft fields are editable from the start (shares still gated
        # on the ISIN check); OK enables for a name or an ISIN, and a
        # blank name is allowed when an ISIN can resolve it server-side.
        self.assertIn("refreshOkState", js)
        self.assertIn("hasIsin", js)
        self.assertIn("Enter a name or an ISIN", js)
        self.assertIn("isin || null", js)
        self.assertIn('setAttribute("disabled"', js)
        self.assertIn('removeAttribute("disabled")', js)
        css = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "styles.css"
        ).read_text(encoding="utf-8")
        self.assertIn(".ok:disabled", css)

    def test_save_refreshes_pair_with_red_flare_fallback(self) -> None:
        js = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "constituents.js"
        ).read_text(encoding="utf-8")
        # Both boxes refresh from the response; red flare only when stale.
        self.assertIn('closest("tr")', js)
        self.assertIn("stale-flash", js)
        # Accepted saves flash green on both boxes of the pair.
        self.assertIn("for (const box of updated)", js)
        self.assertIn('flash(box, "saved-flash")', js)
        css = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "styles.css"
        ).read_text(encoding="utf-8")
        self.assertIn("input.cell-box.editable.stale-flash", css)


class TestStoreConstituentValue(unittest.TestCase):
    def _assets(self, tmp: Path) -> Path:
        db_file = db_path(tmp)
        write_positions(db_file, _ASSETS)
        return db_file

    def _read(self, db_file: Path):
        return _positions(db_file, "default")

    def test_valid_shares_edit_persists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            result = store_constituent_value(
                assets, "equity_portfolio", 0, "shares", "230.5"
            )
            self.assertEqual(result["shares"], 230.5)
            data = self._read(assets)
            self.assertEqual(data["equity_portfolio"][0]["shares"], 230.5)
            # Untouched rows survive the round-trip.
            self.assertEqual(data["equity_portfolio"][1]["shares"], 10)

    def test_shares_edit_recomputes_value_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            cache = {"IE00B4YBJ215": {"price": 99.5}}
            result = store_constituent_value(
                assets, "equity_portfolio", 1, "shares", "12", cache
            )
            self.assertEqual(result["shares"], 12.0)
            self.assertAlmostEqual(result["value"], 12.0 * 99.5)
            self.assertTrue(result["recomputed"])
            data = self._read(assets)
            self.assertEqual(data["equity_portfolio"][1]["shares"], 12.0)
            self.assertAlmostEqual(data["equity_portfolio"][1]["value"], 12.0 * 99.5)

    def test_value_edit_recomputes_shares_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            cache = {"IE00B4YBJ215": {"price": 99.5}}
            result = store_constituent_value(
                assets, "equity_portfolio", 1, "value", "199", cache
            )
            self.assertEqual(result["value"], 199.0)
            self.assertAlmostEqual(result["shares"], 199.0 / 99.5)
            self.assertTrue(result["recomputed"])
            data = self._read(assets)
            self.assertAlmostEqual(data["equity_portfolio"][1]["shares"], 199.0 / 99.5)

    def test_recompute_needs_cached_price(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            # Shares edit without a cached price: value untouched, flagged.
            result = store_constituent_value(
                assets, "equity_portfolio", 1, "shares", "12", {}
            )
            self.assertEqual(result["shares"], 12.0)
            self.assertEqual(result["value"], 500.5)
            self.assertFalse(result["recomputed"])
            # Value edit with existing shares but no price: shares untouched.
            result = store_constituent_value(
                assets, "equity_portfolio", 1, "value", "199", {}
            )
            self.assertEqual(result["shares"], 12.0)
            self.assertFalse(result["recomputed"])
            # Zero price counts as missing (no division by zero).
            result = store_constituent_value(
                assets,
                "equity_portfolio",
                1,
                "shares",
                "12",
                {"IE00B4YBJ215": {"price": 0.0}},
            )
            self.assertFalse(result["recomputed"])

    def test_empty_value_means_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            result = store_constituent_value(
                assets, "cash_portfolio", 0, "value", "   "
            )
            self.assertEqual(result["value"], 0.0)
            self.assertTrue(result["recomputed"])
            self.assertEqual(self._read(assets)["cash_portfolio"][0]["value"], 0.0)

    def test_short_name_edit_persists_without_recompute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            result = store_constituent_value(
                assets, "equity_portfolio", 0, "short_name", "Amundi"
            )
            self.assertEqual(result["short_name"], "Amundi")
            self.assertTrue(result["recomputed"])
            data = self._read(assets)
            self.assertEqual(data["equity_portfolio"][0]["short_name"], "Amundi")
            # Numbers are untouched by a label edit.
            self.assertEqual(data["equity_portfolio"][0]["shares"], 220)
            self.assertIsNone(data["equity_portfolio"][0]["value"])

    def test_short_name_editable_even_on_locked_rows(self) -> None:
        from visual.web.backend.constituents import updatable_fields

        # ISIN-less rows lock shares, but the label stays editable.
        self.assertIn(
            "short_name",
            updatable_fields(
                "cash_portfolio",
                {"name": "Tagesgeld", "broker": "scalable", "ISIN": None},
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            result = store_constituent_value(
                assets, "cash_portfolio", 1, "short_name", "Oskar ETF"
            )
            self.assertEqual(result["short_name"], "Oskar ETF")
            data = self._read(assets)
            self.assertEqual(data["cash_portfolio"][1]["short_name"], "Oskar ETF")
            self.assertEqual(data["cash_portfolio"][1]["shares"], 80)

    def test_real_estate_value_and_debt_recompute_equity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = db_path(Path(tmp))
            write_positions(
                assets,
                {
                    "real_estate_portfolio": [
                        {
                            "name": "Home",
                            "value": 350000,
                            "debt": 200000,
                            "broker": "realestate",
                        }
                    ]
                },
            )
            result = store_constituent_value(
                assets, "real_estate_portfolio", 0, "value", "400000"
            )
            self.assertEqual(result["value"], 400000.0)
            self.assertEqual(result["debt"], 200000.0)
            self.assertEqual(result["equity"], 200000.0)
            self.assertTrue(result["recomputed"])

            result = store_constituent_value(
                assets, "real_estate_portfolio", 0, "debt", "250000"
            )
            self.assertEqual(result["value"], 400000.0)
            self.assertEqual(result["debt"], 250000.0)
            self.assertEqual(result["equity"], 150000.0)

            row = self._read(assets)["real_estate_portfolio"][0]
            self.assertEqual(row["value"], 400000.0)
            self.assertEqual(row["debt"], 250000.0)
            self.assertEqual(row["equity"], 150000.0)
            with sqlite3.connect(assets) as conn:
                stored = conn.execute(
                    "SELECT equity, value, debt FROM user_real_estate"
                ).fetchone()
                legacy = conn.execute(
                    "SELECT COUNT(*) FROM user_positions "
                    "WHERE bucket = 'real_estate_portfolio'"
                ).fetchone()[0]
            self.assertEqual(stored, (150000.0, 400000.0, 250000.0))
            self.assertEqual(legacy, 0)

    def test_real_estate_locks_shares_and_isin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = db_path(Path(tmp))
            write_positions(
                assets,
                {
                    "real_estate_portfolio": [
                        {
                            "name": "Home",
                            "value": 350000,
                            "debt": 200000,
                            "broker": "realestate",
                        }
                    ]
                },
            )
            for field in ("shares", "ISIN"):
                with self.subTest(field=field):
                    with self.assertRaises(ValueError):
                        store_constituent_value(
                            assets, "real_estate_portfolio", 0, field, "1"
                        )
            # The label stays editable like every other row.
            result = store_constituent_value(
                assets, "real_estate_portfolio", 0, "short_name", "Home"
            )
            self.assertEqual(result["short_name"], "Home")

    def test_rejects_bad_address_field_and_junk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            before = read_positions(assets)
            for bucket, index, field, value in [
                ("nope", 0, "shares", "1"),
                ("equity_portfolio", 99, "shares", "1"),
                ("equity_portfolio", 0, "price", "1"),
                ("equity_portfolio", 0, "ISIN", "IE00X"),
                ("equity_portfolio", 0, "shares", "abc"),
                ("equity_portfolio", 0, "shares", float("nan")),
                ("equity_portfolio", 0, "shares", True),
                ("equity_portfolio", 0, "short_name", True),
                ("equity_portfolio", 0, "short_name", 123),
                ("equity_portfolio", 0, "short_name", "x" * 33),
                ("equity_portfolio", 0, "shares", "1" * 17),
            ]:
                with self.subTest(bucket=bucket, index=index, field=field, value=value):
                    with self.assertRaises(ValueError):
                        store_constituent_value(assets, bucket, index, field, value)
            self.assertEqual(read_positions(assets), before)

    def test_rejects_locked_cells(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            # Shares without an ISIN are locked...
            with self.assertRaises(ValueError):
                store_constituent_value(assets, "cash_portfolio", 0, "shares", "5")
            # ...but value stays editable on the very same row...
            result = store_constituent_value(
                assets, "cash_portfolio", 0, "value", "150"
            )
            self.assertEqual(result["value"], 150.0)
            # ...and shares are editable wherever an ISIN exists,
            # regardless of broker.
            result = store_constituent_value(
                assets, "cash_portfolio", 1, "shares", "81", {}
            )
            self.assertEqual(result["shares"], 81.0)
            self.assertFalse(result["recomputed"])
            # Only the two accepted edits touched the file.
            data = self._read(assets)
            self.assertEqual(data["cash_portfolio"][0]["value"], 150.0)
            self.assertEqual(data["cash_portfolio"][1]["shares"], 81.0)
            self.assertEqual(data["cash_portfolio"][1]["value"], 10100)

    def test_editability_follows_isin_not_broker(self) -> None:
        from visual.web.backend.constituents import updatable_fields

        for broker in ("scalable", "oskar", "check24", "tf-bank"):
            with self.subTest(broker=broker):
                fields = updatable_fields(
                    "equity_portfolio",
                    {"name": "X", "broker": broker, "ISIN": "IE00X"},
                )
                self.assertEqual(fields, {"short_name", "value", "shares"})
                fields = updatable_fields(
                    "equity_portfolio",
                    {"name": "X", "broker": broker, "ISIN": None},
                )
                self.assertEqual(fields, {"short_name", "value"})
        # Blank strings count as missing.
        self.assertNotIn(
            "shares",
            updatable_fields(
                "equity_portfolio",
                {"name": "X", "broker": "scalable", "ISIN": "   "},
            ),
        )


class TestReorderConstituents(unittest.TestCase):
    def _assets(self, tmp: Path) -> Path:
        db_file = db_path(tmp)
        write_positions(db_file, _ASSETS)
        return db_file

    def _names(self, assets: Path, bucket: str = "equity_portfolio") -> list:
        data = _positions(assets, "default")
        return [row["name"] for row in data[bucket]]

    def test_permute_persists_and_echoes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            result = reorder_constituents(assets, "equity_portfolio", [1, 0])
            self.assertEqual(result, {"order": [1, 0]})
            self.assertEqual(
                self._names(assets), ["Trade Republic ETF", "Amundi Core"]
            )
            # Other buckets are untouched.
            data = _positions(assets, "default")
            self.assertEqual(data["cash_portfolio"][0]["name"], "Tagesgeld")

    def test_identity_order_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            before = _positions(assets, "default")
            result = reorder_constituents(assets, "equity_portfolio", [0, 1])
            self.assertEqual(result, {"order": [0, 1]})
            self.assertEqual(
                _positions(assets, "default"), before
            )

    def test_rejects_bad_orders_and_leaves_store_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            before = read_positions(assets)
            for bucket, order in [
                ("nope", [0, 1]),
                ("equity_portfolio", [0, 0]),
                ("equity_portfolio", [0]),
                ("equity_portfolio", [0, 1, 2]),
                ("equity_portfolio", [1]),
                ("equity_portfolio", []),
                ("equity_portfolio", "01"),
                ("equity_portfolio", [0, "1"]),
                ("equity_portfolio", [0, True]),
                ("equity_portfolio", None),
                ("equity_portfolio", [0, -1]),
            ]:
                with self.subTest(bucket=bucket, order=order):
                    with self.assertRaises(ValueError):
                        reorder_constituents(assets, bucket, order)
            self.assertEqual(read_positions(assets), before)

    def test_rejects_unknown_user_without_creating_a_portfolio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = db_path(tmp)
            write_positions(assets, _ASSETS, user="alice")
            # A user with no portfolio cannot be reordered, and the failed
            # call must not silently create one.
            with self.assertRaises(ValueError):
                reorder_constituents(assets, "equity_portfolio", [0])
            self.assertEqual(read_positions(assets, user="default"), {})


class TestKnownBrokers(unittest.TestCase):
    def test_seven_icon_brokers_with_marks_and_sections(self) -> None:
        brokers = known_brokers()
        self.assertEqual(
            [b["id"] for b in brokers],
            [
                "oskar",
                "scalable",
                "traderepublic",
                "check24",
                "alte-leipziger",
                "cryptowallet",
                "realestate",
            ],
        )
        for entry in brokers:
            self.assertIn(entry["id"], entry["mark"])
            self.assertTrue(
                "icons/" in entry["mark"] or "<svg" in entry["mark"]
            )
        by_id = {b["id"]: b for b in brokers}
        self.assertEqual(
            by_id["cryptowallet"]["sections"], ["crypto_portfolio"]
        )
        self.assertEqual(
            by_id["realestate"]["sections"], ["real_estate_portfolio"]
        )
        # Generic brokers carry no sections field (offered everywhere).
        self.assertNotIn("sections", by_id["scalable"])
        self.assertNotIn("sections", by_id["oskar"])


class TestFreshUserSections(unittest.TestCase):
    """A user with no assets yet still gets the full set of classes."""

    def _store(self, tmp: Path, payload: object) -> Path:
        db_file = db_path(tmp)
        write_positions(
            db_file,
            payload if isinstance(payload, dict) else {},
            user="alice",
        )
        write_cache(db_file, {})
        return db_file

    def test_empty_user_gets_every_canonical_class(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = self._store(Path(tmp), {})
            sections = load_constituents(db_file, "alice")
        self.assertEqual(
            [label for _, label, _ in sections],
            [
                "Equity",
                "Fixed Income",
                "Commodities / Inflation",
                "Cryptocurrencies",
                "Fixed Maturity",
                "Cash",
                "Annuities",
                "Real Estate Equity",
                "Private Equity",
            ],
        )
        self.assertTrue(all(rows == [] for _, _, rows in sections))

    def test_null_user_gets_every_canonical_class(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = self._store(Path(tmp), None)
            sections = load_constituents(db_file, "alice")
        self.assertEqual(len(sections), 9)
        self.assertTrue(all(rows == [] for _, _, rows in sections))

    def test_extra_buckets_of_other_users_are_not_shown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = db_path(tmp)
            write_positions(db_file, {}, user="alice")
            write_positions(
                db_file,
                {"weird_extra_bucket": [{"name": "C"}]},
                user="bob",
            )
            write_cache(db_file, {})
            sections = load_constituents(db_file, "alice")
        self.assertNotIn("Weird Extra Bucket", [label for _, label, _ in sections])

    def test_add_button_on_every_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = self._store(Path(tmp), {})
            page = render_constituents_page(load_constituents(db_file, "alice"))
        # One "+" per class, so an empty portfolio can be filled.
        self.assertEqual(page.count('class="add-row"'), 9)
        for bucket in (
            "equity_portfolio",
            "bond_portfolio",
            "commodity_portfolio",
            "fixed_maturity_bond_portfolio",
            "cash_portfolio",
            "pension_portfolio",
            "crypto_portfolio",
            "real_estate_portfolio",
            "private_equity_portfolio",
        ):
            self.assertIn(f'data-bucket="{bucket}"', page)


class TestAddConstituent(unittest.TestCase):
    def _assets(self, tmp: Path) -> Path:
        db_file = db_path(tmp)
        write_positions(db_file, _ASSETS)
        return db_file

    def _database(self, tmp: Path) -> Path:
        db_file = db_path(tmp)
        write_positions(db_file, {})
        return db_file

    def test_real_estate_rows_get_realestate_broker_forced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = self._database(Path(tmp))
            display = add_constituent(
                db_file,
                "real_estate_portfolio",
                name="Rental Flat",
                value="350000",
                debt="200000",
                broker="scalable",  # posted choice is ignored
                cache=None,
            )
            self.assertEqual(display["broker"], "realestate")
            self.assertEqual(display["value"], 350000.0)
            self.assertEqual(display["debt"], 200000.0)
            self.assertEqual(display["equity"], 150000.0)
            self.assertIsNone(display["isin"])
            self.assertIsNone(display["shares"])
            self.assertTrue(display["is_real_estate"])
            self.assertTrue(display["editable_value"])
            self.assertTrue(display["editable_debt"])
            self.assertFalse(display["editable_shares"])
            stored = _positions(db_file, "default")["real_estate_portfolio"][0]
            self.assertEqual(stored["broker"], "realestate")
            self.assertEqual(stored["value"], 350000.0)
            self.assertEqual(stored["debt"], 200000.0)
            self.assertEqual(stored["equity"], 150000.0)
            with sqlite3.connect(db_file) as conn:
                self.assertEqual(
                    conn.execute(
                        "SELECT equity, value, debt FROM user_real_estate"
                    ).fetchone(),
                    (150000.0, 350000.0, 200000.0),
                )
            # The persisted row renders the stylized house icon.
            self.assertIn("icons/realestate.svg", _render_row(display))

    def test_real_estate_add_ignores_isin_and_shares(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = self._database(Path(tmp))
            display = add_constituent(
                db_file,
                "real_estate_portfolio",
                name="Home",
                isin="IE000BI8OT95",
                shares="12",
                value="350000",
                broker="realestate",
                cache={"IE000BI8OT95": {"price": 81.25}},
            )
            self.assertIsNone(display["isin"])
            self.assertIsNone(display["shares"])
            self.assertIsNone(display["price"])
            self.assertEqual(display["debt"], 0.0)
            self.assertEqual(display["equity"], 350000.0)
            stored = _positions(db_file, "default")["real_estate_portfolio"][0]
            self.assertIsNone(stored["ISIN"])
            self.assertIsNone(stored["shares"])
            self.assertEqual(stored["debt"], 0.0)
            self.assertEqual(stored["equity"], 350000.0)

    def test_real_estate_add_requires_a_home_value(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = self._database(Path(tmp))
            for value in (None, "", "   "):
                with self.subTest(value=value):
                    with self.assertRaises(ValueError):
                        add_constituent(
                            db_file,
                            "real_estate_portfolio",
                            name="Home",
                            value=value,
                            debt="200000",
                            broker="realestate",
                        )

    def test_cryptowallet_is_a_valid_broker_for_crypto_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = self._database(Path(tmp))
            display = add_constituent(
                db_file,
                "crypto_portfolio",
                name="BTC wallet",
                value="1234.5",
                broker="cryptowallet",
                cache=None,
            )
            self.assertEqual(display["broker"], "cryptowallet")
            stored = _positions(db_file, "default")["crypto_portfolio"][0]
            self.assertEqual(stored["broker"], "cryptowallet")

    def test_full_row_appends_and_reports_display(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            display = add_constituent(
                assets,
                "equity_portfolio",
                name="  New Fund  ",
                short_name="NF",
                isin="ie000bi8ot95",
                value="100.5",
                shares=7,
                broker="scalable",
                cache={"IE000BI8OT95": {"price": 81.25}},
            )
            self.assertEqual(display["index"], 2)
            self.assertEqual(display["name"], "New Fund")
            self.assertEqual(display["isin"], "IE000BI8OT95")
            self.assertEqual(display["price"], 81.25)
            self.assertTrue(display["editable_shares"])
            self.assertTrue(display["editable_value"])
            self.assertFalse(display["no_quote"])
            data = _positions(assets, "default")
            stored = data["equity_portfolio"][2]
            self.assertEqual(stored["name"], "New Fund")
            self.assertEqual(stored["ISIN"], "IE000BI8OT95")
            self.assertEqual(stored["shares"], 7.0)
            self.assertEqual(stored["value"], 100.5)
            # Other buckets are untouched.
            self.assertEqual(len(data["cash_portfolio"]), 2)

    def test_cached_price_computes_value_from_shares(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = self._database(Path(tmp))
            display = add_constituent(
                db_file,
                "equity_portfolio",
                name="Shares Only",
                isin="DE0001234567",
                shares="5",
                broker="scalable",
                cache={"DE0001234567": {"price": 10.0}},
            )
            self.assertEqual(display["value"], 50.0)
            self.assertEqual(display["shares"], 5.0)
            stored = _positions(db_file, "default")["equity_portfolio"][0]
            self.assertEqual(stored["value"], 50.0)

    def test_cached_price_estimates_shares_from_value(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = self._database(Path(tmp))
            display = add_constituent(
                db_file,
                "equity_portfolio",
                name="Value Only",
                isin="DE0001234567",
                value="100",
                broker="scalable",
                cache={"DE0001234567": {"price": 8.0}},
            )
            self.assertEqual(display["value"], 100.0)
            self.assertEqual(display["shares"], 12.5)
            stored = _positions(db_file, "default")["equity_portfolio"][0]
            self.assertEqual(stored["shares"], 12.5)

    def test_cached_price_leaves_two_given_figures_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = self._database(Path(tmp))
            display = add_constituent(
                db_file,
                "equity_portfolio",
                name="Both Figures",
                isin="DE0001234567",
                value="100",
                shares="5",
                broker="scalable",
                cache={"DE0001234567": {"price": 10.0}},
            )
            self.assertEqual(display["value"], 100.0)
            self.assertEqual(display["shares"], 5.0)

    def test_add_registers_isin_with_the_selected_bucket(self) -> None:
        from storage.repositories import IsinRegistry
        from storage.wiring import isin_backend

        with tempfile.TemporaryDirectory() as tmp:
            db_file = self._database(Path(tmp))
            registry = IsinRegistry(isin_backend(db_file))
            display = add_constituent(
                db_file,
                "bond_portfolio",
                name="New Bond",
                isin="DE0001234567",
                broker="scalable",
                registry=registry,
            )
            self.assertEqual(
                registry.get_bucket_for_isin("DE0001234567"),
                "bond_portfolio",
            )
            stored = read_isin(db_file)
            self.assertEqual(stored["DE0001234567"]["bucket"], "bond_portfolio")
            self.assertTrue(display["needs_full_update"])

    def test_add_only_fills_a_missing_registry_bucket(self) -> None:
        from storage import MemoryStorage
        from storage.records import IsinRecord
        from storage.repositories import IsinRegistry

        with tempfile.TemporaryDirectory() as tmp:
            db_file = self._database(Path(tmp))
            registry = IsinRegistry(MemoryStorage(IsinRecord))
            registry.register_isin("DE0001234567")
            add_constituent(
                db_file,
                "bond_portfolio",
                name="New Bond",
                isin="DE0001234567",
                broker="scalable",
                registry=registry,
            )
            self.assertEqual(
                registry.get_bucket_for_isin("DE0001234567"),
                "bond_portfolio",
            )

            existing = IsinRegistry(MemoryStorage(IsinRecord))
            existing.register_isin("DE0007654321", bucket="equity_portfolio")
            add_constituent(
                db_file,
                "bond_portfolio",
                name="Existing Equity",
                isin="DE0007654321",
                broker="scalable",
                registry=existing,
            )
            self.assertEqual(
                existing.get_bucket_for_isin("DE0007654321"),
                "equity_portfolio",
            )

    def test_add_moves_the_row_into_the_registry_bucket(self) -> None:
        from storage.repositories import IsinRegistry
        from storage.wiring import isin_backend

        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            registry = IsinRegistry(isin_backend(assets))
            registry.register_isin(
                "DE0001234567", bucket="cash_portfolio"
            )
            display = add_constituent(
                assets,
                "equity_portfolio",
                name="Misfiled Bond",
                isin="DE0001234567",
                broker="scalable",
                registry=registry,
            )
            self.assertEqual(display["bucket"], "cash_portfolio")
            self.assertEqual(display["index"], 2)
            data = _positions(assets)
            # Appended last into the registry bucket; earlier rows and
            # the untouched buckets keep their indices.
            self.assertEqual(data["cash_portfolio"][2]["name"], "Misfiled Bond")
            self.assertEqual(data["cash_portfolio"][2]["ISIN"], "DE0001234567")
            self.assertEqual(
                [row["name"] for row in data["cash_portfolio"][:2]],
                ["Tagesgeld", "<evil> & co"],
            )
            self.assertEqual(len(data["equity_portfolio"]), 2)
            # The registry keeps its bucket; it was never overwritten.
            self.assertEqual(
                registry.get_bucket_for_isin("DE0001234567"),
                "cash_portfolio",
            )

    def test_add_into_fixed_maturity_ignores_the_registry_bucket(self) -> None:
        from storage.repositories import IsinRegistry
        from storage.wiring import isin_backend

        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            registry = IsinRegistry(isin_backend(assets))
            registry.register_isin(
                "DE0001234567", bucket="equity_portfolio"
            )
            display = add_constituent(
                assets,
                "fixed_maturity_bond_portfolio",
                name="Scheduled Bond",
                isin="DE0001234567",
                broker="scalable",
                registry=registry,
            )
            self.assertEqual(
                display["bucket"], "fixed_maturity_bond_portfolio"
            )
            self.assertEqual(display["index"], 0)
            data = _positions(assets)
            stored = data["fixed_maturity_bond_portfolio"][0]
            self.assertEqual(stored["name"], "Scheduled Bond")
            self.assertEqual(len(data["equity_portfolio"]), 2)
            self.assertEqual(
                registry.get_bucket_for_isin("DE0001234567"),
                "equity_portfolio",
            )

    def test_registry_fixed_maturity_pulls_the_row_in(self) -> None:
        from storage.repositories import IsinRegistry
        from storage.wiring import isin_backend

        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            registry = IsinRegistry(isin_backend(assets))
            registry.register_isin(
                "DE0001234567",
                bucket="fixed_maturity_bond_portfolio",
            )
            display = add_constituent(
                assets,
                "equity_portfolio",
                name="Maturing Bond",
                isin="DE0001234567",
                broker="scalable",
                registry=registry,
            )
            self.assertEqual(
                display["bucket"], "fixed_maturity_bond_portfolio"
            )
            stored = _positions(assets)["fixed_maturity_bond_portfolio"][0]
            self.assertEqual(stored["name"], "Maturing Bond")
            self.assertEqual(len(_positions(assets)["equity_portfolio"]), 2)

    def test_add_without_registry_bucket_stays_in_the_posted_bucket(
        self,
    ) -> None:
        from storage.repositories import IsinRegistry
        from storage.wiring import isin_backend

        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            registry = IsinRegistry(isin_backend(assets))
            registry.register_isin("DE0001234567", name="Untitled Fund")
            display = add_constituent(
                assets,
                "bond_portfolio",
                name="New Bond",
                isin="DE0001234567",
                broker="scalable",
                registry=registry,
            )
            self.assertEqual(display["bucket"], "bond_portfolio")
            self.assertEqual(display["index"], 0)
            stored = _positions(assets)["bond_portfolio"][0]
            self.assertEqual(stored["name"], "New Bond")
            # The posted bucket was registered on the (bucketless) row.
            self.assertEqual(
                registry.get_bucket_for_isin("DE0001234567"),
                "bond_portfolio",
            )

    def test_add_uses_cache_to_decide_whether_a_full_update_is_needed(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = self._database(Path(tmp))
            price_only = add_constituent(
                db_file,
                "equity_portfolio",
                name="Price Only",
                isin="DE0001234567",
                broker="scalable",
                cache={"DE0001234567": {"price": 10.0}},
            )
            self.assertTrue(price_only["needs_full_update"])

            with_splits = add_constituent(
                db_file,
                "equity_portfolio",
                name="With Splits",
                isin="DE0007654321",
                broker="scalable",
                cache={
                    "DE0007654321": {
                        "price": 10.0,
                        "countries": {"Germany": 1.0},
                        "sectors": {"Financials": 1.0},
                    }
                },
            )
            self.assertFalse(with_splits["needs_full_update"])

    def test_minimal_row_defaults_to_nulls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            display = add_constituent(
                assets, "cash_portfolio", name="Spare", broker="scalable",
            )
            self.assertEqual(display["index"], 2)
            self.assertIsNone(display["isin"])
            self.assertIsNone(display["value"])
            self.assertIsNone(display["shares"])
            self.assertTrue(display["no_quote"])
            self.assertFalse(display["editable_shares"])
            self.assertTrue(display["editable_value"])

    def test_rejects_junk_and_leaves_store_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            before = read_positions(assets)
            for kwargs in [
                {"name": "X", "broker": "nope"},
                {"name": "   ", "broker": "scalable"},
                {"name": "X", "broker": "scalable", "isin": "TOOSHORT"},
                {"name": "X", "broker": "scalable", "isin": "not an isin!!"},
                {"name": "X", "broker": "scalable", "value": "abc"},
                {"name": "X", "broker": "scalable", "shares": float("nan")},
                {"name": "X", "broker": "scalable", "short_name": True},
                {"broker": "scalable"},
            ]:
                with self.subTest(kwargs=kwargs):
                    with self.assertRaises(ValueError):
                        add_constituent(assets, "equity_portfolio", **kwargs)
            # Junk rows are rejected and leave the store untouched...
            self.assertEqual(read_positions(assets), before)
            # ...while an unknown bucket is created, so the first row of a
            # class the user does not hold yet can be added.
            add_constituent(assets, "nope", name="X", broker="scalable")
            stored = _positions(assets, "default")
            self.assertEqual([row["name"] for row in stored["nope"]], ["X"])


class TestDeleteConstituent(unittest.TestCase):
    def _assets(self, tmp: Path) -> Path:
        db_file = db_path(tmp)
        write_positions(db_file, _ASSETS)
        return db_file

    def test_delete_removes_row_and_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            result = delete_constituent(assets, "equity_portfolio", 0)
            self.assertEqual(result, {"deleted": True, "rows": 1})
            data = _positions(assets, "default")
            self.assertEqual(
                [row["name"] for row in data["equity_portfolio"]],
                ["Trade Republic ETF"],
            )
            # Other buckets are untouched.
            self.assertEqual(len(data["cash_portfolio"]), 2)

    def test_delete_last_row_empties_bucket(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = db_path(tmp)
            write_positions(
                assets, {"equity_portfolio": [{"name": "Solo"}]}
            )
            result = delete_constituent(assets, "equity_portfolio", 0)
            self.assertEqual(result, {"deleted": True, "rows": 0})
            data = _positions(assets, "default")
            self.assertEqual(data.get("equity_portfolio", []), [])

    def test_rejects_bad_address_and_leaves_store_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            assets = self._assets(Path(tmp))
            before = read_positions(assets)
            for bucket, index in [
                ("nope", 0),
                ("equity_portfolio", 2),
                ("equity_portfolio", -1),
                ("equity_portfolio", "0"),
                ("equity_portfolio", True),
                ("equity_portfolio", None),
            ]:
                with self.subTest(bucket=bucket, index=index):
                    with self.assertRaises(ValueError):
                        delete_constituent(assets, bucket, index)
            self.assertEqual(read_positions(assets), before)


class TestNumberFormatting(unittest.TestCase):
    def _page(self) -> str:
        assets = {
            "equity_portfolio": [
                {
                    "name": "Decimals",
                    "shares": 220.0,
                    "value": 500.50,
                    "broker": "scalable",
                    "ISIN": "IE00X",
                }
            ]
        }
        cache = {"IE00X": {"price": 81.256}}
        with tempfile.TemporaryDirectory() as tmp:
            db_file = db_path(tmp)
            write_positions(db_file, assets)
            write_cache(db_file, cache)
            sections = load_constituents(db_file)
        return render_constituents_page(sections)

    def test_exactly_two_decimals(self) -> None:
        page = self._page()
        self.assertIn(">81.26<", page)
        self.assertIn('value="500.50"', page)
        self.assertIn('value="220.00"', page)
        self.assertNotIn("81.256", page)

    def test_euro_suffix_outside_value_and_price_boxes(self) -> None:
        page = self._page()
        self.assertEqual(page.count('<span class="unit">Euro</span>'), 2)
        self.assertIn(
            '<input class="cell-box editable" value="500.50" '
            'data-field="value" data-bucket="equity_portfolio" data-index="0" '
            'data-original="500.50" aria-label="value" maxlength="16" /> '
            '<span class="unit">Euro</span>',
            page,
        )
        self.assertIn(
            '<span class="cell-box locked" data-field="price">81.26</span> '
            '<span class="unit">Euro</span>',
            page,
        )

    def test_headers_right_justified_with_fixed_columns(self) -> None:
        css = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "styles.css"
        ).read_text(encoding="utf-8")
        self.assertIn("th,\ntd {", css)
        self.assertIn("width: 6rem", css)
        self.assertIn("input.cell-box.editable", css)

    def test_alte_leipziger_broker_mark(self) -> None:
        assets = {
            "equity_portfolio": [
                {
                    "name": "AL Fund",
                    "shares": 5,
                    "value": 100,
                    "broker": "alte-leipziger",
                    "ISIN": None,
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            db_file = db_path(tmp)
            write_positions(db_file, assets)
            write_cache(db_file, {})
            sections = load_constituents(db_file)
        page = render_constituents_page(sections)
        self.assertIn('src="icons/alte-leipziger.png"', page)

    def test_check24_broker_mark(self) -> None:
        assets = {
            "equity_portfolio": [
                {
                    "name": "Check ETF",
                    "shares": 5,
                    "value": 100,
                    "broker": "check24",
                    "ISIN": None,
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            db_file = db_path(tmp)
            write_positions(db_file, assets)
            write_cache(db_file, {})
            sections = load_constituents(db_file)
        page = render_constituents_page(sections)
        self.assertIn('src="icons/check24.png"', page)

    def test_name_cell_right_aligned_with_fixed_columns(self) -> None:
        css = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "styles.css"
        ).read_text(encoding="utf-8")
        self.assertIn("table-layout: fixed", css)
        self.assertIn("td.name", css)
        self.assertIn("text-align: right", css)
        with tempfile.TemporaryDirectory() as tmp:
            db_file = _write_files(Path(tmp))
            sections = load_constituents(db_file)
        page = render_constituents_page(sections)
        self.assertIn('<td class="name"', page)

    def test_everything_right_justified(self) -> None:
        css = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "styles.css"
        ).read_text(encoding="utf-8")
        # Headers, cells and box contents all align right.
        self.assertRegex(css, r"th,\s*\ntd \{\s*\n\s*text-align: right;")
        self.assertIn(".cell-box {", css)
        box_rule = css.split(".cell-box {", 1)[1].split("}", 1)[0]
        self.assertIn("text-align: right", box_rule)

    def test_masthead_keeps_title_and_buttons_in_reserved_columns(self) -> None:
        css = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "styles.css"
        ).read_text(encoding="utf-8")
        # Title column shrinks, button column never overlaps and wraps.
        self.assertIn(".masthead h1 {", css)
        self.assertIn("justify-content: space-between", css)
        self.assertIn("flex-wrap: wrap", css)
        self.assertIn("white-space: nowrap", css)


class _RouteCase(unittest.TestCase):
    """The visualizer server with a logged-in session.

    Every protected request carries the session cookie the login
    endpoint hands out; the server acts on the session user from now on
    (there is no ``?user=`` parameter any more).
    """

    #: The update endpoint binds the session itself (see
    #: ``DashboardHandler._run_update``).
    bind_update_session = True

    def setUp(self) -> None:
        self._holder = tempfile.TemporaryDirectory()
        self.addCleanup(self._holder.cleanup)
        tmp = Path(self._holder.name)
        self.root = tmp / "visualizer"
        self.root.mkdir()
        (self.root / "index.html").write_text("DASHBOARD", encoding="utf-8")
        (self.root / "login.html").write_text("LOGIN PAGE", encoding="utf-8")
        self.db = _write_files(tmp)
        self.users = _write_users(tmp)
        # Updates run in stubbed child processes (threads), so
        # ``cli.update.main`` patches apply and no real worker spawns.
        del _SPAWNED_STUBS[:]
        from unittest.mock import patch

        spawn_patch = patch(
            "visual.web.backend.serve._spawn_update_process",
            side_effect=_stub_spawn_update_process,
        )
        spawn_patch.start()
        self.addCleanup(spawn_patch.stop)
        # Isolate the stub worker from the real config file: the worker
        # reads ini defaults, which must not leak repo settings into tests.
        env_patch = patch.dict(os.environ, {"ASALLOC_CONFIG": str(tmp / "nope.ini")})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        handler = functools.partial(
            DashboardHandler,
            directory=str(self.root),
            db_file=str(self.db),
        )
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        self.addCleanup(self._httpd.shutdown)
        # Log in: the session cookie every protected request carries.
        self.cookie = self._login()

    # -- requests ------------------------------------------------------
    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def _login(
        self, user: str = _USER, incognito: bool = False, password: str = ""
    ) -> str:
        """Log in over HTTP; returns the session cookie."""
        return _login_cookie(self.port, user, incognito, password)

    def _get(
        self, path: str, cookie: str | None | object = _SESSION
    ) -> tuple[int, str]:
        """GET (redirects followed); returns (status, body)."""
        req = urllib.request.Request(self._url(path))
        if cookie is _SESSION:
            cookie = self.cookie
        if cookie:
            req.add_header("Cookie", cookie)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", errors="replace")

    def _raw(
        self,
        path: str,
        cookie: str | None | object = _SESSION,
        method: str = "GET",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], str]:
        """Request without redirect following; returns (status, headers, body)."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port)
        try:
            sent = dict(headers or {})
            if cookie is _SESSION:
                cookie = self.cookie
            if cookie:
                sent["Cookie"] = cookie
            conn.request(method, path, body=data, headers=sent)
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
        finally:
            conn.close()

    def _post_json(
        self,
        path: str,
        payload: dict,
        cookie: str | None | object = _SESSION,
    ) -> tuple[int, str]:
        """POST a JSON body with the session cookie; returns (status, body)."""
        req = urllib.request.Request(
            self._url(path),
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        if cookie is _SESSION:
            cookie = self.cookie
        if cookie:
            req.add_header("Cookie", cookie)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", errors="replace")

    def _post(self, payload: dict) -> tuple[int, str]:
        return self._post_json("/api/constituents", payload)

    def _post_order(self, payload: dict) -> tuple[int, str]:
        return self._post_json("/api/constituents/order", payload)

    def _post_delete(self, payload: dict) -> tuple[int, str]:
        return self._post_json("/api/constituents/delete", payload)

    def _post_add(self, payload: dict) -> tuple[int, str]:
        return self._post_json("/api/constituents/add", payload)

    def _post_check_isin(self, payload: dict) -> tuple[int, str]:
        return self._post_json("/api/constituents/check-isin", payload)

    def _post_name(self, payload: dict) -> tuple[int, str]:
        return self._post_json("/api/constituents/name", payload)

    def _post_update(self, payload: dict | None = None) -> tuple[int, str]:
        return self._post_json("/api/update", {} if payload is None else payload)

    def _post_path(self, path: str, payload: dict | None = None) -> tuple[int, str]:
        return self._post_json(path, {} if payload is None else payload)


class TestConstituentsRoute(_RouteCase):
    def test_constituents_renders_table(self) -> None:
        for path in ("/constituents", "/constituents/"):
            status, body = self._get(path)
            self.assertEqual(status, 200, path)
            self.assertIn("Amundi Core", body)
            self.assertIn("81.25", body)
            self.assertIn("<table>", body)

    def test_constituents_needs_a_session(self) -> None:
        status, headers, _ = self._raw("/constituents", cookie=None)
        self.assertEqual(status, 302)
        self.assertEqual(headers["location"], "/login")

    def test_constituents_shows_the_session_users_portfolio(self) -> None:
        # The store knows a second user: their session shows their rows.
        write_positions(
            self.db,
            {
                "equity_portfolio": [
                    {
                        "name": "Alice Fund",
                        "shares": 1,
                        "value": 2,
                        "broker": "scalable",
                        "ISIN": None,
                    }
                ]
            },
            user="alice",
        )
        # Logging in needs an account in the users table.
        write_users(self.db, {"alice": ""})
        cookie = self._login("alice")
        status, body = self._get("/constituents", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn("Alice Fund", body)
        self.assertNotIn("Amundi Core", body)

    def test_api_constituents_needs_a_session(self) -> None:
        status, headers, _ = self._raw(
            "/api/constituents",
            cookie=None,
            method="POST",
            data=json.dumps(
                {
                    "bucket": "equity_portfolio",
                    "index": 0,
                    "field": "shares",
                    "value": "1",
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 302)
        self.assertEqual(headers["location"], "/login")

    def test_api_session_reports_the_logged_in_user(self) -> None:
        status, _, body = self._raw("/api/session")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"user": _USER, "incognito": False})

    def test_an_expired_session_is_no_session(self) -> None:
        # The session store expires sessions after 30 minutes: an
        # expired cookie is worth nothing, so the login page comes back.
        import sqlite3
        import time

        cookie = self.cookie
        session_id = cookie.split("=", 1)[1]
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "UPDATE sessions SET expires_at = ? WHERE session_id = ?",
                (time.time() - 1, session_id),
            )
        status, _, body = self._raw("/api/session", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIsNone(json.loads(body)["user"])
        status, headers, _ = self._raw("/constituents", cookie=cookie)
        self.assertEqual(status, 302)
        self.assertEqual(headers["location"], "/login")

    def test_login_rejects_an_unknown_user(self) -> None:
        status, _, body = self._raw(
            "/api/login",
            cookie=None,
            method="POST",
            data=json.dumps({"user": "nobody"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 404)
        self.assertIn("unknown user: nobody", body)

    def test_logout_ends_the_session(self) -> None:
        status, _, body = self._raw(
            "/api/logout",
            method="POST",
            data=b"{}",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True, "redirect": "/login"})
        # The session is gone: the page is out of reach again.
        status, headers, _ = self._raw("/constituents", cookie=self.cookie)
        self.assertEqual(status, 302)
        self.assertEqual(headers["location"], "/login")

    def test_constituents_holds_incognito_in_overview_link(self) -> None:
        status, body = self._get("/constituents?incognito=true")
        self.assertEqual(status, 200)
        self.assertIn(
            '<a id="overview-link" class="nav-button" '
            'href="/dashboard?incognito=true">Dashboard</a>',
            body,
        )
        status, body = self._get("/constituents")
        self.assertEqual(status, 200)
        self.assertIn(
            '<a id="overview-link" class="nav-button" href="/dashboard">Dashboard</a>',
            body,
        )

    def test_dashboard_has_incognito_button(self) -> None:
        index = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "index.html"
        ).read_text(encoding="utf-8")
        self.assertIn('id="incognito-link"', index)
        self.assertIn('href="/dashboard?incognito=true"', index)
        self.assertIn('aria-label="Incognito mode"', index)
        self.assertIn('class="incognito-glyph"', index)
        self.assertTrue(
            (
                Path(__file__).resolve().parent.parent
                / "visual"
                / "web"
                / "frontend"
                / "icons"
                / "incognito.svg"
            ).is_file()
        )
        css = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "styles.css"
        ).read_text(encoding="utf-8")
        self.assertIn(".incognito-glyph", css)
        self.assertIn('url("icons/incognito.svg")', css)
        self.assertIn('[aria-pressed="true"]', css)
        dashboard_js = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "dashboard.js"
        ).read_text(encoding="utf-8")
        self.assertIn("wireIncognitoToggle", dashboard_js)
        self.assertIn("URLSearchParams", dashboard_js)
        self.assertIn("aria-pressed", dashboard_js)
        # The Edit href carries the incognito state and the selected user
        # through the shared query helper.
        self.assertIn('urlWithParams("/constituents"', dashboard_js)

    def test_overview_navigates_via_link_href(self) -> None:
        js = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "constituents.js"
        ).read_text(encoding="utf-8")
        # The Dashboard href carries the gallery mode; the return trip
        # must use it instead of a hardcoded path.
        self.assertIn('link.getAttribute("href")', js)

    def test_post_edit_persists_to_disk(self) -> None:
        status, body = self._post(
            {
                "bucket": "equity_portfolio",
                "index": 0,
                "field": "shares",
                "value": "230.5",
            }
        )
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["shares"], 230.5)
        self.assertAlmostEqual(payload["value"], 230.5 * 81.25)
        self.assertTrue(payload["recomputed"])
        data = _positions(self.db, "default")
        self.assertEqual(data["equity_portfolio"][0]["shares"], 230.5)
        self.assertAlmostEqual(data["equity_portfolio"][0]["value"], 230.5 * 81.25)

    def test_post_empty_means_zero(self) -> None:
        status, body = self._post(
            {"bucket": "cash_portfolio", "index": 0, "field": "value", "value": ""}
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(body),
            {
                "value": 0.0,
                "shares": None,
                "debt": None,
                "equity": None,
                "short_name": None,
                "recomputed": True,
            },
        )

    def test_post_short_name_persists_to_disk(self) -> None:
        status, body = self._post(
            {
                "bucket": "equity_portfolio",
                "index": 0,
                "field": "short_name",
                "value": "Amundi",
            }
        )
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["short_name"], "Amundi")
        self.assertTrue(payload["recomputed"])
        data = _positions(self.db, "default")
        self.assertEqual(data["equity_portfolio"][0]["short_name"], "Amundi")
        self.assertEqual(data["equity_portfolio"][0]["shares"], 220)

    def test_post_order_persists_to_disk(self) -> None:
        status, body = self._post_order(
            {"bucket": "equity_portfolio", "order": [1, 0]}
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"order": [1, 0]})
        data = _positions(self.db, "default")
        self.assertEqual(
            [row["name"] for row in data["equity_portfolio"]],
            ["Trade Republic ETF", "Amundi Core"],
        )

    def test_post_order_rejects_junk_and_leaves_file_untouched(self) -> None:
        before = read_positions(self.db)
        for payload in [
            {"bucket": "nope", "order": [0, 1]},
            {"bucket": "equity_portfolio", "order": [0, 0]},
            {"bucket": "equity_portfolio", "order": [0]},
            {"bucket": "equity_portfolio", "order": "nope"},
            {"bucket": "equity_portfolio"},
        ]:
            with self.subTest(payload=payload):
                status, _ = self._post_order(payload)
                self.assertEqual(status, 400)
        self.assertEqual(read_positions(self.db), before)

    def test_post_delete_persists_to_disk(self) -> None:
        status, body = self._post_delete(
            {"bucket": "equity_portfolio", "index": 0}
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"deleted": True, "rows": 1})
        data = _positions(self.db, "default")
        self.assertEqual(
            [row["name"] for row in data["equity_portfolio"]],
            ["Trade Republic ETF"],
        )

    def test_post_delete_rejects_junk_and_leaves_file_untouched(self) -> None:
        before = read_positions(self.db)
        for payload in [
            {"bucket": "nope", "index": 0},
            {"bucket": "equity_portfolio", "index": 5},
            {"bucket": "equity_portfolio", "index": -1},
            {"bucket": "equity_portfolio", "index": "0"},
            {"bucket": "equity_portfolio"},
        ]:
            with self.subTest(payload=payload):
                status, _ = self._post_delete(payload)
                self.assertEqual(status, 400)
        self.assertEqual(read_positions(self.db), before)

    def test_post_name_persists_the_portfolio_name(self) -> None:
        status, body = self._post_name({"name": "My Portfolio"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"name": "My Portfolio"})
        self.assertEqual(
            assets_portfolio_name(self.db, "default"), "My Portfolio"
        )
        # The positions are untouched.
        self.assertIn("equity_portfolio", read_positions(self.db))
        # The page shows the new name.
        status, page = self._get("/constituents")
        self.assertEqual(status, 200)
        self.assertIn('value="My Portfolio"', page)

    def test_post_name_rejects_a_blank_name(self) -> None:
        before = (
            assets_portfolio_name(self.db, "default"),
            read_positions(self.db),
        )
        status, _ = self._post_name({"name": "   "})
        self.assertEqual(status, 400)
        self.assertEqual(
            (
                assets_portfolio_name(self.db, "default"),
                read_positions(self.db),
            ),
            before,
        )

    def test_post_name_needs_a_session(self) -> None:
        status, headers, _ = self._raw(
            "/api/constituents/name",
            cookie=None,
            method="POST",
            data=json.dumps({"name": "X"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 302)
        self.assertEqual(headers["location"], "/login")

    def test_post_add_persists_and_returns_row(self) -> None:
        status, body = self._post_add(
            {
                "bucket": "equity_portfolio",
                "name": "New Fund",
                "short_name": "NF",
                "isin": "IE000BI8OT95",
                "value": 100.5,
                "shares": 7,
                "broker": "scalable",
            }
        )
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["index"], 2)
        self.assertTrue(payload["needs_full_update"])
        self.assertIn("<tr ", payload["row"])
        self.assertIn("New Fund", payload["row"])
        self.assertIn('data-index="2"', payload["row"])
        data = _positions(self.db, "default")
        self.assertEqual(data["equity_portfolio"][2]["name"], "New Fund")
        self.assertEqual(data["equity_portfolio"][2]["ISIN"], "IE000BI8OT95")
        registry = read_isin(self.db)
        self.assertEqual(
            registry["IE000BI8OT95"]["bucket"], "equity_portfolio"
        )

    def test_post_add_skips_full_update_when_geo_sector_cache_exists(self) -> None:
        write_cache(
            self.db,
            {
                "DE0001234567": {
                    "price": 10.0,
                    "countries": {"Germany": 1.0},
                    "sectors": {"Financials": 1.0},
                }
            },
        )
        status, body = self._post_add(
            {
                "bucket": "bond_portfolio",
                "name": "Cached Bond",
                "isin": "DE0001234567",
                "value": 100,
                "broker": "scalable",
            }
        )
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertFalse(payload["needs_full_update"])
        registry = read_isin(self.db)
        self.assertEqual(registry["DE0001234567"]["bucket"], "bond_portfolio")

    def test_post_add_moves_row_into_the_registry_bucket(self) -> None:
        write_isin(self.db, {"DE0007654321": {"bucket": "bond_portfolio"}})
        status, body = self._post_add(
            {
                "bucket": "equity_portfolio",
                "name": "Misfiled Bond",
                "isin": "DE0007654321",
                "value": 100,
                "broker": "scalable",
            }
        )
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["index"], 0)
        self.assertIn('data-bucket="bond_portfolio"', payload["row"])
        self.assertIn("Misfiled Bond", payload["row"])
        data = _positions(self.db, "default")
        self.assertEqual(data["bond_portfolio"][0]["name"], "Misfiled Bond")
        self.assertEqual(len(data["equity_portfolio"]), 2)
        registry = read_isin(self.db)
        self.assertEqual(registry["DE0007654321"]["bucket"], "bond_portfolio")

    def test_post_add_into_fixed_maturity_ignores_the_registry_bucket(
        self,
    ) -> None:
        write_isin(self.db, {"DE0007654321": {"bucket": "equity_portfolio"}})
        status, body = self._post_add(
            {
                "bucket": "fixed_maturity_bond_portfolio",
                "name": "Scheduled Bond",
                "isin": "DE0007654321",
                "value": 100,
                "broker": "scalable",
            }
        )
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["index"], 0)
        self.assertIn(
            'data-bucket="fixed_maturity_bond_portfolio"', payload["row"]
        )
        data = _positions(self.db, "default")
        stored = data["fixed_maturity_bond_portfolio"][0]
        self.assertEqual(stored["name"], "Scheduled Bond")
        self.assertEqual(len(data["equity_portfolio"]), 2)
        registry = read_isin(self.db)
        self.assertEqual(
            registry["DE0007654321"]["bucket"], "equity_portfolio"
        )

    def test_post_add_resolves_blank_name_from_isin(self) -> None:
        from unittest.mock import patch

        with patch(
            "position.justetf_position.just_etf_name",
            return_value="Resolved Fund",
        ), patch(
            "visual.web.backend.serve.fetch_price_for_isin",
            return_value=None,
        ) as fetch:
            status, body = self._post_add(
                {
                    "bucket": "equity_portfolio",
                    "name": "",
                    "isin": "DE0001234567",
                    "value": 100,
                    "broker": "scalable",
                }
            )
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertIn("Resolved Fund", payload["row"])
        data = _positions(self.db, "default")
        self.assertEqual(data["equity_portfolio"][2]["name"], "Resolved Fund")
        registry = read_isin(self.db)
        self.assertEqual(registry["DE0001234567"]["name"], "Resolved Fund")
        fetch.assert_called_once_with(str(self.db), "DE0001234567", "default")

    def test_post_add_uses_cached_price_without_fetching(self) -> None:
        from unittest.mock import patch

        with patch(
            "visual.web.backend.serve.fetch_price_for_isin"
        ) as fetch:
            status, body = self._post_add(
                {
                    "bucket": "equity_portfolio",
                    "name": "Cached Fund",
                    "isin": "IE000BI8OT95",
                    "value": 100,
                    "broker": "scalable",
                }
            )
        self.assertEqual(status, 200)
        self.assertIn("81.25", json.loads(body)["row"])
        stored = _positions(self.db, "default")["equity_portfolio"][-1]
        self.assertAlmostEqual(stored["shares"], 100 / 81.25)
        fetch.assert_not_called()

    def test_post_add_fetches_missing_price_after_registration(self) -> None:
        from unittest.mock import patch

        def fake_fetch(db_file, isin, user):
            self.assertEqual(
                read_isin(self.db)[isin]["bucket"], "bond_portfolio"
            )
            return 42.0

        with patch(
            "visual.web.backend.serve.fetch_price_for_isin",
            side_effect=fake_fetch,
        ) as fetch:
            status, body = self._post_add(
                {
                    "bucket": "bond_portfolio",
                    "name": "New Bond",
                    "isin": "DE0001234567",
                    "value": 100,
                    "broker": "scalable",
                }
            )
        self.assertEqual(status, 200)
        self.assertIn("42.00", json.loads(body)["row"])
        stored = _positions(self.db, "default")["bond_portfolio"][-1]
        self.assertAlmostEqual(stored["shares"], 100 / 42.0)
        fetch.assert_called_once_with(
            str(self.db), "DE0001234567", "default"
        )

    def test_post_add_computes_value_from_fetched_price(self) -> None:
        from unittest.mock import patch

        with patch(
            "visual.web.backend.serve.fetch_price_for_isin",
            return_value=42.0,
        ):
            status, body = self._post_add(
                {
                    "bucket": "equity_portfolio",
                    "name": "Shares Only",
                    "isin": "DE0001234567",
                    "shares": 3,
                    "broker": "scalable",
                }
            )
        self.assertEqual(status, 200)
        self.assertIn("126.00", json.loads(body)["row"])
        stored = _positions(self.db, "default")["equity_portfolio"][-1]
        self.assertEqual(stored["value"], 126.0)

    def test_post_add_blank_unresolved_name_is_rejected(self) -> None:
        from unittest.mock import patch

        before = read_positions(self.db)
        with patch(
            "position.justetf_position.just_etf_name",
            return_value=None,
        ), patch(
            "visual.web.backend.serve.fetch_price_for_isin"
        ) as fetch:
            status, _ = self._post_add(
                {
                    "bucket": "equity_portfolio",
                    "name": "",
                    "isin": "DE0001234567",
                    "value": 100,
                    "broker": "scalable",
                }
            )
        self.assertEqual(status, 400)
        self.assertEqual(read_positions(self.db), before)
        fetch.assert_not_called()

    def test_post_add_rejects_junk_and_leaves_file_untouched(self) -> None:
        before = read_positions(self.db)
        for payload in [
            {"bucket": "equity_portfolio", "name": "   ", "broker": "scalable"},
            {"bucket": "equity_portfolio", "name": "X", "broker": "nope"},
            {"bucket": "equity_portfolio", "name": "X", "broker": "scalable",
             "isin": "SHORT"},
            {"bucket": "equity_portfolio", "name": "X", "broker": "scalable",
             "value": "abc"},
            {"bucket": "equity_portfolio", "broker": "scalable"},
        ]:
            with self.subTest(payload=payload):
                status, _ = self._post_add(payload)
                self.assertEqual(status, 400)
        self.assertEqual(read_positions(self.db), before)
        # An unknown bucket is created instead of rejected, so a fresh user
        # can add a row to a class they hold nothing in yet.
        status, _ = self._post_add({"bucket": "nope", "name": "X", "broker": "scalable"})
        self.assertEqual(status, 200)
        stored = _positions(self.db, "default")
        self.assertEqual([row["name"] for row in stored["nope"]], ["X"])

    def test_get_brokers_lists_marks(self) -> None:
        status, body = self._get("/api/constituents/brokers")
        self.assertEqual(status, 200)
        brokers = json.loads(body)["brokers"]
        self.assertEqual(len(brokers), 7)
        self.assertEqual(
            [b["id"] for b in brokers],
            [
                "oskar",
                "scalable",
                "traderepublic",
                "check24",
                "alte-leipziger",
                "cryptowallet",
                "realestate",
            ],
        )
        for entry in brokers:
            self.assertTrue("icons/" in entry["mark"] or "<svg" in entry["mark"])
        by_id = {b["id"]: b for b in brokers}
        self.assertEqual(by_id["realestate"]["sections"], ["real_estate_portfolio"])
        self.assertNotIn("sections", by_id["scalable"])

    def test_post_check_isin_reports_name_price_and_existence(self) -> None:
        from unittest.mock import patch

        with patch(
            "position.justetf_position.just_etf_name",
            return_value="Amundi Core MSCI World UCITS ETF Acc",
        ):
            status, body = self._post_check_isin({"isin": "IE000BI8OT95"})
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(body),
            {
                "exists": True,
                "name": "Amundi Core MSCI World UCITS ETF Acc",
                "price": 81.25,
            },
        )
        with patch(
            "position.justetf_position.just_etf_name",
            return_value=None,
        ), patch(
            "position.justetf_position.just_etf_product_url_exists",
            return_value=False,
        ):
            status, body = self._post_check_isin({"isin": "XX0000000000"})
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(body), {"exists": False, "name": None, "price": None}
        )

    def test_post_check_isin_rejects_blank(self) -> None:
        for payload in [{"isin": "   "}, {"isin": 123}, {}]:
            with self.subTest(payload=payload):
                status, _ = self._post_check_isin(payload)
                self.assertEqual(status, 400)

    def test_post_rejects_junk_and_leaves_file_untouched(self) -> None:
        before = read_positions(self.db)
        for payload in [
            {"bucket": "nope", "index": 0, "field": "shares", "value": "1"},
            {"bucket": "equity_portfolio", "index": 9, "field": "shares", "value": "1"},
            {"bucket": "equity_portfolio", "index": 0, "field": "price", "value": "1"},
            {"bucket": "equity_portfolio", "index": 0, "field": "shares", "value": "abc"},
            # Forged edit of a locked shares cell (row without ISIN).
            {"bucket": "cash_portfolio", "index": 0, "field": "shares", "value": "5"},
        ]:
            with self.subTest(payload=payload):
                status, _ = self._post(payload)
                self.assertEqual(status, 400)
        self.assertEqual(read_positions(self.db), before)

    def test_post_unknown_endpoint_is_404(self) -> None:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/nope",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req)
            self.fail("expected HTTPError")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 404)

    def test_post_update_runs_lite_refresh_at_error_level(self) -> None:
        import logging
        from unittest.mock import patch

        seen = {}

        def fake_main(ctx) -> None:
            seen["config"] = ctx.config
            seen["level"] = logging.getLogger().level

        before = logging.getLogger().level
        with (
            patch("cli.update.main", side_effect=fake_main),
            patch("visual.web.backend.serve._quiesce_update_units"),
            patch("visual.web.backend.serve._restore_update_timer"),
        ):
            status, body = self._post_update()
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"updated": True})
        config = seen["config"]
        self.assertFalse(config.fetch_prices)
        self.assertFalse(config.fetch_geosplit)
        self.assertFalse(config.fetch_sectorsplit)
        self.assertFalse(config.fetch_oskar)
        self.assertFalse(config.fetch_scalable)
        self.assertFalse(config.fetch_traderepublic)
        self.assertFalse(hasattr(config, "plot_clear"))
        self.assertFalse(hasattr(config, "plot_incognito"))
        self.assertEqual(seen["level"], logging.ERROR)
        self.assertEqual(logging.getLogger().level, before)
        self.assertEqual(str(config.server.db_file), str(self.db))
        # The update runs for the session user (no ?user= parameter).
        self.assertEqual(config.user, _USER)

    def test_post_update_failure_is_500(self) -> None:
        from unittest.mock import patch

        with (
            patch("cli.update.main", side_effect=RuntimeError("boom")),
            patch("visual.web.backend.serve._quiesce_update_units"),
            patch("visual.web.backend.serve._restore_update_timer"),
        ):
            status, body = self._post_update()
        self.assertEqual(status, 500)
        self.assertIn("boom", body)
        self.assertNotIn("Traceback", body)

    def test_post_update_reads_ini_defaults(self) -> None:
        from unittest.mock import patch

        seen = {}
        ini = Path(self._holder.name) / "asalloc.ini"
        ini.write_text(
            "[server]\nport = 1\n"
            "[update]\nfetch_geosplit = True\n"
            "fetch_sectorsplit = True\n"
            "[plotter]\noutput_dir = plots\n",
            encoding="utf-8",
        )

        def fake_main(ctx) -> None:
            seen["config"] = ctx.config

        with (
            patch("cli.update.main", side_effect=fake_main),
            patch("visual.web.backend.serve._quiesce_update_units"),
            patch("visual.web.backend.serve._restore_update_timer"),
            patch.dict(os.environ, {"ASALLOC_CONFIG": str(ini)}),
        ):
            status, _ = self._post_update()
        self.assertEqual(status, 200)
        config = seen["config"]
        # Lite POST carries no flags: ini values apply.
        self.assertTrue(config.fetch_geosplit)
        self.assertTrue(config.fetch_sectorsplit)
        self.assertFalse(config.fetch_prices)
        self.assertFalse(hasattr(config, "plot_clear"))
        self.assertFalse(hasattr(config, "plot_incognito"))
        self.assertEqual(
            config.plotter_config.output_dir, ini.parent / "plots"
        )
        # Explicit handler arguments still win over ini.
        self.assertEqual(str(config.server.db_file), str(self.db))

    def test_post_update_fat_mode_only_fetches_prices(self) -> None:
        import logging
        from unittest.mock import patch

        seen = {}

        def fake_main(ctx) -> None:
            seen["config"] = ctx.config
            seen["level"] = logging.getLogger().level

        before = logging.getLogger().level
        with (
            patch("cli.update.main", side_effect=fake_main),
            patch("visual.web.backend.serve._quiesce_update_units"),
            patch("visual.web.backend.serve._restore_update_timer"),
        ):
            status, body = self._post_update({"mode": "fat"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"updated": True})
        config = seen["config"]
        self.assertTrue(config.fetch_prices)
        self.assertFalse(config.fetch_geosplit)
        self.assertFalse(config.fetch_sectorsplit)
        self.assertFalse(config.fetch_oskar)
        self.assertFalse(config.fetch_scalable)
        self.assertFalse(config.fetch_traderepublic)
        self.assertFalse(hasattr(config, "plot_clear"))
        self.assertFalse(hasattr(config, "plot_incognito"))
        self.assertEqual(seen["level"], logging.ERROR)
        self.assertEqual(logging.getLogger().level, before)

    def test_post_update_garbage_body_falls_back_to_lite(self) -> None:
        from unittest.mock import patch

        seen = {}

        def fake_main(ctx) -> None:
            seen["config"] = ctx.config

        with (
            patch("cli.update.main", side_effect=fake_main),
            patch("visual.web.backend.serve._quiesce_update_units"),
            patch("visual.web.backend.serve._restore_update_timer"),
        ):
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.port}/api/update",
                data=b"not json{{{",
                headers={"Content-Type": "application/json", "Cookie": self.cookie},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                status = resp.status
        self.assertEqual(status, 200)
        self.assertFalse(seen["config"].fetch_prices)
        self.assertFalse(seen["config"].fetch_geosplit)
        self.assertFalse(seen["config"].fetch_sectorsplit)
        self.assertFalse(hasattr(seen["config"], "plot_clear"))
        self.assertFalse(hasattr(seen["config"], "plot_incognito"))

    def test_update_status_idle(self) -> None:
        status, body = self._get("/api/update")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertFalse(payload["updating"])
        self.assertIn("last_ok", payload)
        self.assertIn("last_error", payload)

    def test_update_status_needs_a_session(self) -> None:
        status, headers, _ = self._raw("/api/update", cookie=None)
        self.assertEqual(status, 302)
        self.assertEqual(headers["location"], "/login")

    def test_update_status_tracks_running_job(self) -> None:
        import threading as _threading
        from unittest.mock import patch

        entered = _threading.Event()
        release = _threading.Event()
        self.addCleanup(release.set)

        def fake_main(ctx) -> None:
            entered.set()
            release.wait(timeout=30)

        results: dict = {}

        def run() -> None:
            try:
                with (
                    patch("cli.update.main", side_effect=fake_main),
                    patch("visual.web.backend.serve._quiesce_update_units"),
                    patch("visual.web.backend.serve._restore_update_timer"),
                ):
                    results["update"] = self._post_update()
            except Exception as exc:  # never lose thread errors silently
                results["error"] = exc

        thread = _threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            self.assertTrue(entered.wait(timeout=30))
            status, body = self._get("/api/update")
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)["updating"])
        finally:
            release.set()
            thread.join(timeout=30)
        self.assertFalse(thread.is_alive(), "update thread did not finish")
        self.assertNotIn("error", results)
        self.assertEqual(results["update"][0], 200)
        status, body = self._get("/api/update")
        payload = json.loads(body)
        self.assertFalse(payload["updating"])
        self.assertTrue(payload["last_ok"])

    def test_quiesce_failure_aborts_update(self) -> None:
        from unittest.mock import patch

        with (
            patch(
                "visual.web.backend.serve._quiesce_update_units",
                side_effect=RuntimeError("no systemd"),
            ),
            patch("cli.update.main") as no_run,
            patch(
                "visual.web.backend.serve._restore_update_timer"
            ) as no_restore,
        ):
            status, body = self._post_update()
        self.assertEqual(status, 500)
        self.assertIn("update not started", body)
        no_run.assert_not_called()
        no_restore.assert_not_called()
        # The job flag clears, so a later update is not stuck at 409.
        with (
            patch("cli.update.main"),
            patch("visual.web.backend.serve._quiesce_update_units"),
            patch("visual.web.backend.serve._restore_update_timer"),
        ):
            status, _ = self._post_update()
        self.assertEqual(status, 200)

    def test_timer_restored_after_successful_update(self) -> None:
        from unittest.mock import patch

        with (
            patch("cli.update.main"),
            patch("visual.web.backend.serve._quiesce_update_units"),
            patch(
                "visual.web.backend.serve._restore_update_timer"
            ) as restore,
        ):
            status, _ = self._post_update()
        self.assertEqual(status, 200)
        restore.assert_called_once_with()

    def test_timer_restored_after_failed_update(self) -> None:
        from unittest.mock import patch

        with (
            patch("cli.update.main", side_effect=RuntimeError("boom")),
            patch("visual.web.backend.serve._quiesce_update_units"),
            patch(
                "visual.web.backend.serve._restore_update_timer"
            ) as restore,
        ):
            status, _ = self._post_update()
        self.assertEqual(status, 500)
        restore.assert_called_once_with()

    def test_dashboard_sync_button_polls_status(self) -> None:
        dashboard_js = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "dashboard.js"
        ).read_text(encoding="utf-8")
        self.assertIn("pollUpdateStatus", dashboard_js)
        self.assertIn("/api/update", dashboard_js)
        self.assertIn("last_ok", dashboard_js)
        self.assertIn("aria-disabled", dashboard_js)
        css = (
            Path(__file__).resolve().parent.parent
            / "visual"
            / "web"
            / "frontend"
            / "styles.css"
        ).read_text(encoding="utf-8")
        self.assertIn("sync-spin", css)

    def test_missing_portfolios_yield_502_without_traceback(self) -> None:
        import sqlite3

        # The session survives, but the database holds no portfolio at all:
        # the constituents page cannot render and must fail cleanly.
        with sqlite3.connect(self.db) as conn:
            conn.execute("DELETE FROM user_portfolios")
        handler = functools.partial(
            DashboardHandler,
            directory=str(self.root),
            db_file=str(self.db),
        )
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)
        req = urllib.request.Request(f"http://127.0.0.1:{port}/constituents")
        # The session lives in the same database, so this server knows it.
        req.add_header("Cookie", self.cookie)
        try:
            urllib.request.urlopen(req)
            self.fail("expected HTTPError")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 502)
            body = exc.read().decode("utf-8", errors="replace")
            self.assertIn("constituents unavailable", body)
            self.assertNotIn("Traceback", body)


class TestUpdateSessionBinding(_RouteCase):
    """The update endpoint runs for the logged-in user."""

    def test_post_update_runs_for_the_session_user(self) -> None:
        from unittest.mock import patch

        seen = {}

        def fake_main(ctx) -> None:
            seen["config"] = ctx.config

        with (
            patch("cli.update.main", side_effect=fake_main),
            patch("visual.web.backend.serve._quiesce_update_units"),
            patch("visual.web.backend.serve._restore_update_timer"),
        ):
            status, body = self._post_update()
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"updated": True})
        # The update runs for the session user (no ?user= parameter).
        self.assertEqual(seen["config"].user, _USER)


class TestUpdateCancellation(_RouteCase):
    """Same server fixture as the route tests (see _RouteCase)."""

    def test_cancel_without_job(self) -> None:
        status, body = self._post_path("/api/cancel")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"cancelled": False})

    def test_overlapping_update_returns_409(self) -> None:
        import threading as _threading
        from unittest.mock import patch

        entered = _threading.Event()
        release = _threading.Event()
        self.addCleanup(release.set)

        def fake_main(ctx) -> None:
            entered.set()
            release.wait(timeout=30)

        results: dict = {}

        def first() -> None:
            try:
                with (
                    patch("cli.update.main", side_effect=fake_main),
                    patch("visual.web.backend.serve._quiesce_update_units"),
                    patch("visual.web.backend.serve._restore_update_timer"),
                ):
                    results["first"] = self._post_path("/api/update")
            except Exception as exc:  # never lose thread errors silently
                results["error"] = exc

        thread = _threading.Thread(target=first, daemon=True)
        thread.start()
        try:
            self.assertTrue(entered.wait(timeout=30))
            with patch("cli.update.main") as no_run:
                status, body = self._post_path("/api/update")
                no_run.assert_not_called()
            self.assertEqual(status, 409)
            self.assertIn("already in progress", body)
        finally:
            release.set()
            thread.join(timeout=30)
        self.assertFalse(thread.is_alive(), "first update thread did not finish")
        self.assertNotIn("error", results)
        self.assertEqual(results["first"][0], 200)

    def test_cancel_terminates_process(self) -> None:
        import threading as _threading
        from unittest.mock import patch

        entered = _threading.Event()
        release = _threading.Event()
        self.addCleanup(release.set)

        def fake_main(ctx) -> None:
            entered.set()
            release.wait(timeout=30)

        results: dict = {}

        def run_update() -> None:
            try:
                with (
                    patch("cli.update.main", side_effect=fake_main),
                    patch("visual.web.backend.serve._quiesce_update_units"),
                    patch("visual.web.backend.serve._restore_update_timer"),
                ):
                    results["update"] = self._post_path("/api/update")
            except Exception as exc:  # never lose thread errors silently
                results["error"] = exc

        thread = _threading.Thread(target=run_update, daemon=True)
        thread.start()
        try:
            self.assertTrue(entered.wait(timeout=30))
            proc = _SPAWNED_STUBS[-1]
            status, body = self._post_path("/api/cancel")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"cancelled": True})
            self.assertTrue(proc.terminate_called)
        finally:
            release.set()
            thread.join(timeout=30)
        self.assertFalse(thread.is_alive(), "update thread did not finish")
        self.assertNotIn("error", results)
        status, body = results["update"]
        self.assertEqual(status, 409)
        self.assertIn("cancelled", body)

    def test_cancel_stops_running_update(self) -> None:
        import threading as _threading
        from unittest.mock import patch

        from position.factory import UpdateCancelled

        entered = _threading.Event()

        def fake_main(ctx) -> None:
            self.assertIsNotNone(ctx.cancel_event)
            entered.set()
            if not ctx.cancel_event.wait(timeout=30):
                raise RuntimeError("cancel never arrived")
            raise UpdateCancelled("cancelled by user")

        results: dict = {}

        def run_update() -> None:
            try:
                with (
                    patch("cli.update.main", side_effect=fake_main),
                    patch("visual.web.backend.serve._quiesce_update_units"),
                    patch("visual.web.backend.serve._restore_update_timer"),
                ):
                    results["update"] = self._post_path("/api/update")
            except Exception as exc:  # never lose thread errors silently
                results["error"] = exc

        thread = _threading.Thread(target=run_update, daemon=True)
        thread.start()
        try:
            self.assertTrue(entered.wait(timeout=30))
            status, body = self._post_path("/api/cancel")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"cancelled": True})
            thread.join(timeout=30)
        finally:
            if thread.is_alive():
                # Never leave a wedged server thread behind.
                self.fail("update thread did not finish after cancel")
        self.assertNotIn("error", results)
        status, body = results["update"]
        self.assertEqual(status, 409)
        self.assertIn("cancelled", body)


class TestUpdateUnits(unittest.TestCase):
    def test_run_systemctl_success(self) -> None:
        from unittest.mock import Mock, patch

        with patch("subprocess.run") as run:
            run.return_value = Mock(returncode=0, stdout="", stderr="")
            from visual.web.backend.serve import _run_systemctl

            _run_systemctl("stop", "asalloc-update.timer")
        run.assert_called_once_with(
            ["systemctl", "--user", "stop", "asalloc-update.timer"],
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_run_systemctl_failure_reports_stderr(self) -> None:
        from unittest.mock import Mock, patch

        from visual.web.backend.serve import _run_systemctl

        with patch("subprocess.run") as run:
            run.return_value = Mock(
                returncode=1, stdout="", stderr="Unit not found."
            )
            with self.assertRaisesRegex(RuntimeError, "Unit not found"):
                _run_systemctl("stop", "asalloc-update.timer")

    def test_run_systemctl_missing_binary(self) -> None:
        from unittest.mock import patch

        from visual.web.backend.serve import _run_systemctl

        with patch("subprocess.run", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(RuntimeError, "systemctl not found"):
                _run_systemctl("stop", "asalloc-update.timer")

    def test_run_systemctl_timeout(self) -> None:
        import subprocess
        from unittest.mock import patch

        from visual.web.backend.serve import _run_systemctl

        with patch(
            "subprocess.run", side_effect=subprocess.TimeoutExpired("x", 60)
        ):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                _run_systemctl("stop", "asalloc-update.timer")

    def test_quiesce_partial_failure_restores_service(self) -> None:
        from unittest.mock import patch

        from visual.web.backend.serve import _quiesce_update_units

        calls = []

        def fake_run(*args: str) -> None:
            calls.append(args)
            if args[:2] == ("stop", "asalloc-update.timer"):
                raise RuntimeError("timer stop failed")

        with patch(
            "visual.web.backend.serve._run_systemctl", side_effect=fake_run
        ):
            with self.assertRaisesRegex(RuntimeError, "timer stop failed"):
                _quiesce_update_units()
        self.assertEqual(
            calls,
            [
                ("stop", "asalloc-update.service"),
                ("stop", "asalloc-update.timer"),
                ("start", "asalloc-update.service"),
            ],
        )

    def test_status_payload_shape(self) -> None:
        from visual.web.backend.serve import _update_status_payload

        payload = _update_status_payload()
        self.assertFalse(payload["updating"])
        self.assertIn("last_ok", payload)
        self.assertIn("last_error", payload)

    def test_terminate_process_kills_real_process(self) -> None:
        import multiprocessing
        import time

        from visual.web.backend.serve import _terminate_process

        proc = multiprocessing.get_context("spawn").Process(
            target=time.sleep, args=(60,), daemon=True
        )
        proc.start()
        try:
            self.assertTrue(proc.is_alive())
            self.assertTrue(_terminate_process(proc))
        finally:
            if proc.is_alive():
                proc.kill()
            proc.join(timeout=10)
        self.assertFalse(proc.is_alive())

    def test_terminate_process_dead_is_noop(self) -> None:
        from unittest.mock import Mock

        from visual.web.backend.serve import _terminate_process

        proc = Mock()
        proc.is_alive.return_value = False
        self.assertTrue(_terminate_process(proc))
        proc.terminate.assert_not_called()
        proc.kill.assert_not_called()

    def test_terminate_process_escalates_to_kill(self) -> None:
        from unittest.mock import Mock

        from visual.web.backend.serve import _terminate_process

        proc = Mock()
        proc.is_alive.side_effect = [True, True, True, False]
        self.assertTrue(_terminate_process(proc))
        proc.terminate.assert_called_once_with()
        proc.kill.assert_called_once_with()

    def test_terminate_process_gives_up_on_unkillable(self) -> None:
        from unittest.mock import Mock

        from visual.web.backend.serve import _terminate_process

        proc = Mock()
        proc.is_alive.return_value = True
        self.assertFalse(_terminate_process(proc))
        proc.terminate.assert_called_once_with()
        proc.kill.assert_called_once_with()


class TestDatabaseBackendRoute(unittest.TestCase):
    """The route with the database backend: every store is one table.

    The server is started the way the sqlite backend starts it: no
    per-store files, just the database. The price cache is a table
    there too, so an edit finds the quote and recomputes the sibling
    figure - the red flare means it did not.
    """

    def setUp(self) -> None:
        self._holder = tempfile.TemporaryDirectory()
        self.addCleanup(self._holder.cleanup)
        tmp = Path(self._holder.name)
        self.root = tmp / "visualizer"
        self.root.mkdir()
        (self.root / "index.html").write_text("DASHBOARD", encoding="utf-8")
        (self.root / "login.html").write_text("LOGIN PAGE", encoding="utf-8")
        self.db = tmp / "asalloc.db"
        self._seed()
        handler = functools.partial(
            DashboardHandler,
            directory=str(self.root),
            db_file=str(self.db),
        )
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        self.addCleanup(self._httpd.shutdown)
        # Log in: the session lives in the database too.
        self.cookie = _login_cookie(self.port, _USER)

    def _seed(self) -> None:
        """The stores in the database: the portfolio, the quotes, the account."""
        from storage.records import (
            CacheEntry,
            PositionRecord,
            UserPortfolioRecord,
            UserRecord,
        )
        from storage.sqlite_storage import SqliteStorage

        cache = SqliteStorage(self.db, "cache", CacheEntry)
        cache.open()
        for isin, entry in _CACHE.items():
            cache.put(CacheEntry(isin, entry))
        users = SqliteStorage(self.db, "users", UserRecord)
        users.open()
        users.put(UserRecord(_USER, {"password": ""}))
        users.persist()

        portfolios = SqliteStorage(self.db, "user_portfolios", UserPortfolioRecord)
        portfolios.open()
        portfolios.put(
            UserPortfolioRecord(_USER, {"portfolio_name": "Portfolio"})
        )

        positions = SqliteStorage(self.db, "user_positions", PositionRecord)
        positions.open()
        for bucket, positions_data in _ASSETS.items():
            for idx, pos in enumerate(positions_data):
                positions.put(
                    PositionRecord(
                        username=_USER,
                        bucket=bucket,
                        position_idx=idx,
                        name=pos.get("name", ""),
                        short_name=pos.get("short_name"),
                        isin=pos.get("ISIN"),
                        value=pos.get("value"),
                        shares=pos.get("shares"),
                        broker=pos.get("broker"),
                        dmem=pos.get("DMEM"),
                        dmem_other=pos.get("DMEM_OTHER"),
                        usavn=pos.get("USAVN"),
                    )
                )

        portfolios.persist()
        positions.persist()

    def _get(self, path: str) -> tuple[int, str]:
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        req.add_header("Cookie", self.cookie)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", errors="replace")

    def _post(self, payload: dict) -> tuple[int, str]:
        return self._post_json("/api/constituents", payload)

    def _post_json(self, path: str, payload: dict) -> tuple[int, str]:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        req.add_header("Cookie", self.cookie)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", errors="replace")

    def test_add_registers_the_bucket_in_the_database(self) -> None:
        import sqlite3
        from unittest.mock import patch

        with patch(
            "visual.web.backend.serve.fetch_price_for_isin",
            return_value=None,
        ):
            status, body = self._post_json(
                "/api/constituents/add",
                {
                    "bucket": "bond_portfolio",
                    "name": "New Bond",
                    "isin": "DE0001234567",
                    "value": 100,
                    "broker": "scalable",
                },
            )
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body)["needs_full_update"])
        with sqlite3.connect(self.db) as conn:
            row = conn.execute(
                "SELECT bucket FROM isin_registry WHERE isin = ?",
                ("DE0001234567",),
            ).fetchone()
        self.assertEqual(row, ("bond_portfolio",))

    def test_login_stores_a_thirty_minute_session(self) -> None:
        import sqlite3

        from visual.web.backend.session import SESSION_TTL_SECONDS

        session_id = self.cookie.split("=", 1)[1]
        with sqlite3.connect(self.db) as conn:
            row = conn.execute(
                "SELECT username, incognito, expires_at FROM sessions "
                "WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], _USER)
        self.assertFalse(bool(row[1]))
        now = time.time()
        self.assertGreater(row[2], now)
        self.assertLessEqual(row[2], now + SESSION_TTL_SECONDS + 5)

    def test_an_expired_session_row_is_dropped(self) -> None:
        import sqlite3

        session_id = self.cookie.split("=", 1)[1]
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "UPDATE sessions SET expires_at = ? WHERE session_id = ?",
                (time.time() - 1, session_id),
            )
        status, body = self._get("/api/session")
        self.assertEqual(status, 200, body)
        self.assertIsNone(json.loads(body)["user"])
        with sqlite3.connect(self.db) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_the_page_shows_the_quotes_from_the_database(self) -> None:
        status, body = self._get("/constituents")
        self.assertEqual(status, 200, body)
        self.assertIn("Amundi Core", body)
        self.assertIn("81.25", body)

    def test_an_edit_recomputes_the_sibling_figure(self) -> None:
        # The quote is in the database: the edit finds it and
        # recomputes the value (no red flare).
        status, body = self._post(
            {
                "bucket": "equity_portfolio",
                "index": 1,
                "field": "shares",
                "value": "12",
            }
        )
        self.assertEqual(status, 200, body)
        data = json.loads(body)
        self.assertTrue(data["recomputed"], body)
        self.assertEqual(data["shares"], 12.0)
        self.assertAlmostEqual(data["value"], 12.0 * 99.5)

    def test_the_edit_is_stored_in_the_database(self) -> None:
        from storage.records import PositionRecord
        from storage.repositories import PositionRepository
        from storage.sqlite_storage import SqliteStorage

        status, body = self._post(
            {
                "bucket": "equity_portfolio",
                "index": 1,
                "field": "value",
                "value": "199",
            }
        )
        self.assertEqual(status, 200, body)
        repo = PositionRepository(
            SqliteStorage(self.db, "user_positions", PositionRecord)
        )
        rows = repo.get_for_bucket(_USER, "equity_portfolio")
        self.assertAlmostEqual(rows[1]["shares"], 199.0 / 99.5)
        self.assertEqual(rows[1]["ISIN"], _ASSETS["equity_portfolio"][1]["ISIN"])


if __name__ == "__main__":
    unittest.main()
