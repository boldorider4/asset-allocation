# SPDX-License-Identifier: AGPL-3.0-or-later
"""Real Estate Equity: broker-routed factory position and portfolio total."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cli.context import AppConfig, RuntimeContext, ServerConfig
from portfolio.portfolio import Portfolio
from position.factory import factory
from position.real_estate_equity_position import RealEstateEquityPosition


class TestRealEstateEquityPosition(unittest.TestCase):
    def setUp(self) -> None:
        self._holder = tempfile.TemporaryDirectory()
        self.addCleanup(self._holder.cleanup)
        tmp = Path(self._holder.name)
        self.ctx = RuntimeContext(
            config=AppConfig(
                server=ServerConfig(
                    port=0,
                    address="localhost",
                    directory=tmp,
                    db_file=tmp / "asalloc.db",
                )
            )
        )

    def _position(self, **overrides):
        values = {
            "isin": None,
            "name": "Home",
            "short_name": "H",
            "shares": None,
            "value": 350000.0,
            "debt": 200000.0,
            "broker": "realestate",
            "ctx": self.ctx,
        }
        values.update(overrides)
        return factory(**values)

    def test_factory_routes_the_realestate_broker_by_broker_alone(self) -> None:
        position = self._position()
        self.assertIsInstance(position, RealEstateEquityPosition)
        self.assertEqual(position.home_value, 350000.0)
        self.assertEqual(position.debt, 200000.0)
        self.assertEqual(position.value, 150000.0)
        self.assertIsNone(position.isin)
        self.assertIsNone(position.shares)
        self.assertIsNone(position.price)
        self.assertEqual(position.countries(), [])
        self.assertEqual(position.sectors(), [])

    def test_portfolio_total_uses_equity(self) -> None:
        portfolio = Portfolio(
            "Portfolio",
            [
                {
                    "name": "Home",
                    "short_name": "H",
                    "ISIN": None,
                    "shares": None,
                    "value": 350000.0,
                    "debt": 200000.0,
                    "broker": "realestate",
                }
            ],
            ctx=self.ctx,
        )
        self.assertEqual(portfolio.total_value, 150000.0)
        # Like any rowless position, real estate folds into a constituent
        # wedge (its short_name) instead of vanishing from the sector math.
        self.assertEqual(portfolio.sectors, {"H": 1.0})


if __name__ == "__main__":
    unittest.main()
