# SPDX-License-Identifier: AGPL-3.0-or-later
"""Explicit runtime configuration and per-run state.

Replaces the former module-level globals (``utils.portfolio``,
``utils.FETCH_*``, ``common.PENDING_*``, ``factory.POSITION_SOURCE``,
``visual.DEFAULT_VISUALIZER``, ``scrape.global_*``) with two dataclasses:

* :class:`AppConfig` — immutable-ish run configuration merged from
  ``config.ini`` + CLI flags (+ ``ASALLOC_CONFIG`` env override).
* :class:`RuntimeContext` — mutable per-run state: portfolio data,
  in-memory cache, pending write-backs, fetched broker results.

Every layer (factory, Position, Portfolio, scrape, allocation) takes a
``RuntimeContext`` explicitly instead of reading module globals, so runs
are isolated and tests can build fresh contexts without leakage.
"""

from __future__ import annotations

import argparse
import configparser
import logging
import os
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, TYPE_CHECKING

from cli.common import DEFAULT_USER_NAME
from storage.records import DEFAULT_PORTFOLIO_NAME
from storage.wiring import (
    cache_backend,
    isin_backend,
    positions_backend,
    real_estate_backend,
    user_portfolios_backend,
)

if TYPE_CHECKING:
    from multiprocessing.synchronize import Event as _MultiprocessingEvent

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "config.ini"
DEFAULT_DB_PATH = REPO_ROOT / "asalloc.db"

PositionSource = Literal["justetf", "yfinance"]
PlotterKind = Literal["web", "pie-chart"]

_VALID_SOURCES: tuple[str, ...] = ("justetf", "yfinance")
_VALID_PLOTTERS: tuple[str, ...] = ("web", "pie-chart")
_VALID_LOG_LEVELS: tuple[str, ...] = ("DEBUG", "INFO", "WARNING", "ERROR")

_LEGACY_STORE_KEYS: tuple[str, ...] = (
    "assets_file",
    "cache_file",
    "isin_file",
    "users_file",
)


def _reject_legacy_backend(parser: configparser.ConfigParser) -> None:
    """Reject the removed JSON backend with a migration hint."""
    if not parser.has_option("server", "backend"):
        return
    backend = parser.get("server", "backend", fallback="").strip().lower()
    if backend and backend != "sqlite":
        raise ValueError(
            "the JSON backend has been removed; set [server] db_file and "
            "remove [server] backend from config.ini"
        )


def _reject_legacy_store_keys(parser: configparser.ConfigParser) -> None:
    """Reject legacy per-store JSON paths with a migration hint."""
    if not parser.has_section("update"):
        return
    legacy = [key for key in _LEGACY_STORE_KEYS if parser.has_option("update", key)]
    if legacy:
        raise ValueError(
            "the JSON store paths are no longer supported; remove "
            f"[update] {', '.join(legacy)} and use [server] db_file"
        )


@dataclass
class ServerConfig:
    port: int
    address: str
    directory: Path
    # Disk layout: the served data tree lives at ``directory/data_dir``.
    # Kept separate from the plotter output dir on purpose: one instance
    # may serve what another one wrote.
    data_dir: str = "data"
    # The SQLite database file (one file, one table per store).
    db_file: Path = field(default_factory=lambda: DEFAULT_DB_PATH)


@dataclass
class PlotterConfig:
    """Chart output layout (the write side, independent of the serve side)."""

    output_dir: Path | None = None


@dataclass
class AppConfig:
    """Merged run configuration: ``config.ini`` server section + CLI flags."""

    fetch_prices: bool = False
    fetch_geosplit: bool = False
    fetch_sectorsplit: bool = False
    fetch_oskar: bool = False
    fetch_scalable: bool = False
    fetch_traderepublic: bool = False
    position_source: PositionSource = "justetf"
    plotter: PlotterKind = "web"
    user: str = DEFAULT_USER_NAME
    server: ServerConfig = field(
        default_factory=lambda: ServerConfig(
            port=8765,
            address="localhost",
            directory=Path.home() / ".local" / "asalloc" / "visualizer",
        )
    )
    plotter_config: PlotterConfig = field(default_factory=PlotterConfig)
    log_level: str = "INFO"

    @property
    def ignore_cache(self) -> bool:
        """``--fetch-prices`` implies skipping cached quotes."""
        return self.fetch_prices

    @classmethod
    def config_path(cls, override: Path | None = None) -> Path:
        """Active config file (``ASALLOC_CONFIG`` env, else the repo's)."""
        if override is not None:
            return override
        env = os.environ.get("ASALLOC_CONFIG")
        if env:
            return Path(env).expanduser()
        return DEFAULT_CONFIG_PATH

    @classmethod
    def _ini_parser(cls, path: Path | None) -> tuple[Path, configparser.ConfigParser]:
        cfg_path = cls.config_path(path)
        parser = configparser.ConfigParser()
        if not cfg_path.is_file():
            raise FileNotFoundError(f"config file not found: {cfg_path}")
        parser.read(cfg_path, encoding="utf-8")
        return cfg_path, parser

    @classmethod
    def ini_has(
        cls, section: str, option: str, path: Path | None = None
    ) -> bool:
        """True when the ini file sets ``option`` in ``section``.

        The built-in defaults do *not* count: a store that is only
        "configured" by a default would point into the repository
        instead of the deployment, so the ini (or an explicit flag) has
        to name it.
        """
        try:
            _, parser = cls._ini_parser(path)
        except FileNotFoundError:
            return False
        return parser.has_option(section, option)

    @classmethod
    def _resolve_ini_path(
        cls, cfg_path: Path, raw: str | None, fallback: Path | None
    ) -> Path | None:
        if not raw or not raw.strip():
            return fallback
        path = Path(raw.strip()).expanduser()
        if not path.is_absolute():
            path = (cfg_path.parent / path).resolve()
        return path

    @classmethod
    def server_from_ini(cls, path: Path | None = None) -> ServerConfig:
        cfg_path, parser = cls._ini_parser(path)
        port = parser.getint("server", "port")
        address = parser.get("server", "address", fallback="localhost").strip() or "localhost"
        raw = parser.get(
            "server",
            "directory",
            fallback=str(Path.home() / ".local" / "asalloc" / "visualizer"),
        )
        directory = Path(raw).expanduser()
        if not directory.is_absolute():
            directory = (cfg_path.parent / directory).resolve()
        data_dir = (
            parser.get("server", "plotter_data_dir", fallback="data").strip() or "data"
        )
        _reject_legacy_backend(parser)
        db_file = DEFAULT_DB_PATH
        raw_db = parser.get("server", "db_file", fallback=None)
        if raw_db and raw_db.strip():
            db_file = Path(raw_db.strip()).expanduser()
            if not db_file.is_absolute():
                db_file = (cfg_path.parent / db_file).resolve()
        return ServerConfig(
            port=port,
            address=address,
            directory=directory,
            data_dir=data_dir,
            db_file=db_file,
        )

    @classmethod
    def _update_from_ini(cls, path: Path | None = None) -> dict[str, Any]:
        """``[update]`` section with today's defaults; missing file → defaults."""
        defaults: dict[str, Any] = {
            "fetch_prices": False,
            "fetch_geosplit": False,
            "fetch_sectorsplit": False,
            "log_level": "INFO",
            "user": DEFAULT_USER_NAME,
        }
        try:
            cfg_path, parser = cls._ini_parser(path)
        except FileNotFoundError:
            return defaults
        if not parser.has_section("update"):
            return defaults
        values = dict(defaults)
        for flag in (
            "fetch_prices",
            "fetch_geosplit",
            "fetch_sectorsplit",
        ):
            values[flag] = parser.getboolean("update", flag, fallback=defaults[flag])
        log_level = parser.get("update", "log_level", fallback="INFO").strip() or "INFO"
        if log_level not in _VALID_LOG_LEVELS:
            raise ValueError(f"unknown log level {log_level!r}")
        values["log_level"] = log_level
        values["user"] = (
            parser.get("update", "user", fallback=DEFAULT_USER_NAME).strip()
            or DEFAULT_USER_NAME
        )
        _reject_legacy_store_keys(parser)
        return values

    @classmethod
    def _plotter_from_ini(cls, path: Path | None = None) -> tuple[PlotterKind, PlotterConfig]:
        """``[plotter]`` section; missing file/keys → today's defaults."""
        try:
            cfg_path, parser = cls._ini_parser(path)
        except FileNotFoundError:
            return "web", PlotterConfig()
        kind = parser.get("plotter", "type", fallback="web").strip() or "web"
        if kind not in _VALID_PLOTTERS:
            raise ValueError(f"unknown plotter {kind!r}")
        output_raw = parser.get("plotter", "output_dir", fallback=None)
        output_dir = cls._resolve_ini_path(cfg_path, output_raw, fallback=None)
        return kind, PlotterConfig(output_dir=output_dir)  # type: ignore[return-value]

    @classmethod
    def from_ini(cls, path: Path | None = None) -> AppConfig:
        server = cls.server_from_ini(path)
        update = cls._update_from_ini(path)
        kind, plotter_config = cls._plotter_from_ini(path)
        return cls(server=server, plotter=kind, plotter_config=plotter_config, **update)

    @classmethod
    def from_cli(
        cls, args: argparse.Namespace, ini_path: Path | None = None
    ) -> AppConfig:
        """Build from parsed ``update`` args over ini defaults; CLI wins.

        Explicit CLI flags (anything not ``None``) override the ``[update]``
        and ``[plotter]`` sections; unset flags fall back to them, then to
        today's defaults. ``position_source`` and broker fetch flags have
        no ini keys and behave as before.
        """
        try:
            server = cls.server_from_ini(ini_path)
        except FileNotFoundError:
            if ini_path is not None:
                raise
            server = ServerConfig(
                port=8765,
                address="localhost",
                directory=Path.home() / ".local" / "asalloc" / "visualizer",
            )
        ini_update = cls._update_from_ini(ini_path)
        ini_kind, ini_plotter = cls._plotter_from_ini(ini_path)

        # An explicit --db-file wins over the ini's database file.
        db_file_flag = getattr(args, "db_file", None)
        if db_file_flag:
            server = replace(server, db_file=Path(db_file_flag).expanduser())

        def pick(cli_value: Any, ini_value: Any) -> Any:
            return cli_value if cli_value is not None else ini_value

        source = getattr(args, "position_source", "justetf")
        if source not in _VALID_SOURCES:
            raise ValueError(f"unknown position source {source!r}")
        plotter = pick(getattr(args, "plot", None), ini_kind)
        if plotter not in _VALID_PLOTTERS:
            raise ValueError(f"unknown plotter {plotter!r}")
        log_level = pick(getattr(args, "log_level", None), ini_update["log_level"])
        if log_level not in _VALID_LOG_LEVELS:
            raise ValueError(f"unknown log level {log_level!r}")
        return cls(
            fetch_prices=bool(pick(getattr(args, "fetch_prices", None), ini_update["fetch_prices"])),
            fetch_geosplit=bool(pick(getattr(args, "fetch_geosplit", None), ini_update["fetch_geosplit"])),
            fetch_sectorsplit=bool(pick(getattr(args, "fetch_sectorsplit", None), ini_update["fetch_sectorsplit"])),
            fetch_oskar=bool(getattr(args, "fetch_oskar", False)),
            fetch_scalable=bool(getattr(args, "fetch_scalable", False)),
            fetch_traderepublic=bool(getattr(args, "fetch_tr", False)),
            position_source=source,  # type: ignore[arg-type]
            plotter=plotter,  # type: ignore[arg-type]
            user=str(pick(getattr(args, "user", None), ini_update["user"])).strip()
            or DEFAULT_USER_NAME,
            server=server,
            plotter_config=ini_plotter,
            log_level=log_level,
        )


@dataclass
class RuntimeContext:
    """Mutable per-run state; one instance per run/test, never shared."""

    config: AppConfig = field(default_factory=AppConfig)
    portfolio: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # The name of the user's portfolio (the store owns it; the run keeps
    # it so a write does not drop it).
    portfolio_name: str = DEFAULT_PORTFOLIO_NAME
    cache: dict[str, Any] = field(default_factory=dict)
    cache_loaded: bool = False
    cache_dirty: bool = False
    pending_oskar_shares: dict[tuple[str, float], float] = field(default_factory=dict)
    pending_fetched_values: dict[tuple[str, str | None], float] = field(
        default_factory=dict
    )
    oskar_etfs: dict[str, Any] = field(default_factory=dict)
    scalable_holdings: dict[str, Any] = field(default_factory=dict)
    traderepublic_holdings: dict[str, Any] = field(default_factory=dict)
    # Cooperative cancellation for endpoint-triggered runs. Checked per
    # position in ``position.factory``; ``None`` means non-cancellable.
    # Either a threading or a multiprocessing event (child-process runs).
    cancel_event: threading.Event | _MultiprocessingEvent | None = None
    # Lazily built ``CacheRepository`` over the SQLite backend. The plain
    # ``cache`` dict above stays the in-memory source of truth for reads;
    # the repository is the validated write path (see ``restore`` /
    # ``_mirror_cache_row``).
    _cache_repo: Any = field(default=None, init=False, repr=False)
    # Lazily built ``AssetRepository`` over the SQLite backend. The plain
    # ``portfolio`` dict stays the in-memory model mutated by scrapers and
    # persist helpers; the repository owns database persistence only.
    _asset_repo: Any = field(default=None, init=False, repr=False)
    # Lazily built ``IsinRegistry`` over the SQLite backend. Opened
    # eagerly at build so the registry is ready before the first factory
    # lookup.
    _isin_repo: Any = field(default=None, init=False, repr=False)

    # -- portfolio --
    @property
    def asset_repo(self):  # type: ignore[no-untyped-def]
        """Validated assets access: ``AssetRepository`` over the database.

        Lazily built against ``config.server.db_file`` and scoped to
        ``config.user`` — other users' rows are never touched.
        """
        from storage.repositories import (
            AssetRepository,
            PositionRepository,
            RealEstateRepository,
            UserPortfolioRepository,
        )

        if self._asset_repo is None:
            position_repo = PositionRepository(
                positions_backend(self.config.server.db_file),
            )
            portfolio_repo = UserPortfolioRepository(
                user_portfolios_backend(self.config.server.db_file),
            )
            real_estate_repo = RealEstateRepository(
                real_estate_backend(self.config.server.db_file),
            )
            self._asset_repo = AssetRepository(
                self.config.user,
                position_repo=position_repo,
                portfolio_repo=portfolio_repo,
                real_estate_repo=real_estate_repo,
            )
        return self._asset_repo

    @property
    def isin_registry(self):  # type: ignore[no-untyped-def]
        """ISIN registry: ``IsinRegistry`` over the database.

        Lazily built against ``config.server.db_file`` and opened eagerly.
        Factory probe hits and broker bucket mappings stage writes here;
        they become durable only via :meth:`flush_isin_registry` (callers
        own durability — no backend nouns leak past ``persist()``).
        """
        from storage.repositories import IsinRegistry

        if self._isin_repo is None:
            repo = IsinRegistry(isin_backend(self.config.server.db_file))
            repo.open()
            self._isin_repo = repo
        return self._isin_repo

    def load_portfolio(self, path: Path | None = None) -> None:
        repo = (
            self._asset_repo_for(path)
            if path is not None and Path(path) != self.config.server.db_file
            else self.asset_repo
        )
        # The store is the source of truth: read this user's positions
        # straight out of it (a malformed store fails loudly here).
        repo.open()
        self.portfolio_name = repo.portfolio_name
        data = repo.snapshot()
        self.portfolio.clear()
        self.portfolio.update(data)

    def _asset_repo_for(self, path: Path | str):  # type: ignore[no-untyped-def]
        """Short-lived repository bound to an explicit database file."""
        from storage.repositories import (
            AssetRepository,
            PositionRepository,
            RealEstateRepository,
            UserPortfolioRepository,
        )

        path = Path(path)
        return AssetRepository(
            self.config.user,
            position_repo=PositionRepository(positions_backend(path)),
            portfolio_repo=UserPortfolioRepository(
                user_portfolios_backend(path)
            ),
            real_estate_repo=RealEstateRepository(
                real_estate_backend(path)
            ),
        )

    def persist_portfolio(self, path: Path | None = None) -> None:
        if path is not None and Path(path) != self.config.server.db_file:
            repo = self._asset_repo_for(path)
            repo.open()
        else:
            repo = self.asset_repo
        # Replace this user's positions wholesale (other users' rows in the
        # same file stay untouched); the portfolio name rides along.
        repo.restore(self.portfolio, portfolio_name=self.portfolio_name)
        repo.persist()

    # -- cache (in-memory + flush) --
    @property
    def cache_repo(self):  # type: ignore[no-untyped-def]
        """Validated cache access: ``CacheRepository`` over the database.

        Lazily built against ``config.server.db_file``. All cache writes
        in the update path go through here; the plain ``cache`` dict
        remains the in-memory read model (mirrored on every write).
        """
        from storage.repositories import CacheRepository

        if self._cache_repo is None:
            self._cache_repo = CacheRepository(
                cache_backend(self.config.server.db_file)
            )
        return self._cache_repo

    def _mirror_cache_row(self, isin: str) -> None:
        """Copy one validated repository row back into the plain ``cache`` dict."""
        entry = self.cache_repo.get(str(isin))
        if entry is None:
            self.cache.pop(str(isin), None)
        else:
            self.cache[str(isin)] = entry.to_dict()

    def ensure_cache_loaded(self) -> dict[str, Any]:
        if self.cache_loaded:
            # Dict may have been seeded/assigned directly (notably in
            # tests): restore it into the repository so validated reads
            # see it.
            self.cache_repo.restore(self.cache)
            return self.cache
        logger.info("loading cache from %s", self.config.server.db_file)
        self.cache_repo.open()
        self.cache = self.cache_repo.snapshot()
        self.cache_loaded = True
        self.cache_dirty = False
        return self.cache

    def flush_isin_registry(self) -> None:
        """Persist staged registry writes (probe hits, bucket mappings).

        No-op when the registry was never touched: without a built repo
        there is nothing staged, so no file is created. A built-but-clean
        repo is also a no-op — the backend's ``persist()`` skips clean
        state, keeping this safe for every backend (save / commit /
        no-op).
        """
        if self._isin_repo is None:
            return
        self._isin_repo.persist()

    def mark_cache_dirty(self) -> None:
        self.cache_dirty = True

    def flush_cache(self) -> None:
        if not self.cache_loaded or not self.cache_dirty:
            return
        # Dict is the source of truth (it may have been mutated directly):
        # restore, then persist through repository verbs only — no backend
        # nouns (``load``/``save``/``connect``/``commit``) appear here.
        self.cache_repo.restore(self.cache)
        self.cache_repo.persist()
        self.cache_dirty = False
        logger.info("wrote cache to %s", self.config.server.db_file)

    # -- plotter selection (explicit, no module global) --
    def plotter_class(self):  # type: ignore[no-untyped-def]
        from visual import PLOTTERS

        try:
            return PLOTTERS[self.config.plotter]
        except KeyError as exc:
            raise ValueError(f"unknown plotter {self.config.plotter!r}") from exc

    def output_data_dir(self) -> Path:
        """Chart output dir: the configured plotter output dir (or the
        legacy ``server.directory/data`` tree) plus the user's subdir.
        Charts are per user, so the server can serve each user's own
        set. The write side is independent of the serve side on purpose:
        one instance may serve what another one wrote."""
        base = self.config.plotter_config.output_dir
        if base is None:
            base = self.config.server.directory / self.config.server.data_dir
        return base / self.config.user