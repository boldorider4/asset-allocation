# SPDX-License-Identifier: AGPL-3.0-or-later
"""Real Estate Equity: a home's value minus its outstanding mortgage.

Real Estate Equity rows are manual: they carry no ISIN, no vendor quote,
no country and no sector data. The position's :attr:`value` is the
*equity* (home value minus debt), while the stored ``value`` field keeps
the gross home value so the UI can edit both figures independently.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cli.common import REALESTATE
from cli.logger import attach_color_stderr_handler_for_module
from position.position import Position

if TYPE_CHECKING:
    from cli.context import RuntimeContext

logger = logging.getLogger(__name__)
attach_color_stderr_handler_for_module(logger)


class RealEstateEquityPosition(Position):
    """A manually valued property: ``equity = home_value - debt``.

    The class deliberately bypasses :meth:`Position.__init__`: there is
    no ISIN to look up, no price cache to touch and no geo/sector split
    to fetch. It only implements the abstract price hooks (both empty)
    and overrides :attr:`value`.
    """

    def __init__(
        self,
        *,
        name: str | None = None,
        short_name: str | None = None,
        home_value: float,
        debt: float = 0.0,
        broker: str = REALESTATE,
        ctx: RuntimeContext | None = None,
    ) -> None:
        self._ctx = ctx
        self._name = name
        self._short_name = short_name
        self._broker = broker
        self._home_value = float(home_value)
        self._debt = float(debt)
        # A Real Estate Equity row has no vendor identity or market data.
        self._isin = None
        self._shares = None
        self._price = None
        self._countries = []
        self._sectors = []
        self._dmem = None
        self._usavn = None
        self._dmem_other = None
        self._prefer_scrape_value = False
        logger.info(
            "RealEstateEquityPosition: %r home_value=%.2f debt=%.2f",
            name,
            self._home_value,
            self._debt,
        )

    @property
    def home_value(self) -> float:
        """The gross value of the property."""
        return self._home_value

    @property
    def debt(self) -> float:
        """The mortgage still owed on the property."""
        return self._debt

    @property
    def value(self) -> float:
        """The position value used by the portfolio: home value - debt."""
        return self._home_value - self._debt

    def countries(self) -> list[dict[str, float | str]]:
        return []

    def sectors(self) -> list[dict[str, float | str]]:
        return []

    def _fast_info_price(self) -> float | None:
        return None

    def _history_last_close(self) -> float | None:
        return None

    def __str__(self) -> str:
        return (
            f"*************** Real Estate Equity: {self._name} ***************\n"
            f"Home value: {self._home_value:.2f} \n"
            f"Debt: {self._debt:.2f} \n"
            f"Equity: {self.value:.2f} \n"
        )
