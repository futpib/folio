from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from ibkr_tws_http.config import ConfigError
from ibkr_tws_http.config import Settings as IbkrSettings

RESOURCES = {
    "ibkr": ("accounts", "balances", "positions"),
    "bog": ("accounts", "balances", "transactions"),
    "wolt": ("orders",),
    "binance": ("accounts", "balances", "positions", "trades", "income", "interest"),
}
BINANCE_ACCOUNT_MODES = ("auto", "classic", "portfolio", "portfolio_pro", "portfolio_pro_span")


@dataclass(frozen=True)
class GatewaySettings:
    mode: str
    settings_dir: Path
    home: Path = Path("/usr/share/ib-tws")
    startup_timeout_seconds: int = 300

    @classmethod
    def load(cls, data, path):
        if not isinstance(data, dict) or data.keys() - {
            "mode",
            "settings_dir",
            "home",
            "startup_timeout_seconds",
        }:
            raise ConfigError("unknown IB Gateway settings")
        if data.get("mode") not in ("paper", "live"):
            raise ConfigError("gateway.mode must explicitly select paper or live")
        paths = {}
        for key, default in (("settings_dir", None), ("home", "/usr/share/ib-tws")):
            value = data.get(key, default)
            if not isinstance(value, str) or not value or "\x00" in value:
                raise ConfigError(f"gateway.{key} must name a directory")
            value = Path(value).expanduser()
            paths[key] = (value if value.is_absolute() else path.parent / value).resolve()
        timeout = data.get("startup_timeout_seconds", 300)
        if type(timeout) is not int or not 1 <= timeout <= 300:
            raise ConfigError("gateway.startup_timeout_seconds must be between 1 and 300")
        return cls(data["mode"], paths["settings_dir"], paths["home"], timeout)


@dataclass(frozen=True)
class BinanceSettings:
    markets: tuple[str, ...] = ("spot", "usdm")
    spot_symbols: tuple[str, ...] = ()
    usdm_symbols: tuple[str, ...] = ()
    coinm_symbols: tuple[str, ...] = ()
    history_days: int = 90
    key_type: str = "auto"
    account_mode: str = "auto"
    sync_interval_seconds: int = 900
    discover_symbols: bool = True

    @classmethod
    def load(cls, data):
        if not isinstance(data, dict) or data.keys() - {
            "markets",
            "spot_symbols",
            "usdm_symbols",
            "coinm_symbols",
            "history_days",
            "key_type",
            "account_mode",
            "sync_interval_seconds",
            "discover_symbols",
        }:
            raise ConfigError("unknown Binance settings")
        markets = data.get("markets", ["spot", "usdm"])
        if (
            not isinstance(markets, list)
            or not markets
            or any(not isinstance(m, str) or m not in {"spot", "usdm", "coinm"} for m in markets)
            or len(set(markets)) != len(markets)
        ):
            raise ConfigError("binance.markets must select spot, usdm and/or coinm once each")
        symbols = {}
        for market in ("spot", "usdm", "coinm"):
            key = f"{market}_symbols"
            values = data.get(key, [])
            if (
                not isinstance(values, list)
                or len(values) > 50
                or any(
                    not isinstance(v, str) or not re.fullmatch(r"[A-Z0-9_]{1,40}", v)
                    for v in values
                )
                or len(set(values)) != len(values)
                or (values and market not in markets)
            ):
                raise ConfigError(f"binance.{key} needs unique symbols for an enabled market")
            symbols[key] = tuple(values)
        days = data.get("history_days", 90)
        if type(days) is not int or not 1 <= days <= 90:
            raise ConfigError("binance.history_days must be between 1 and 90")
        key_type = data.get("key_type", "auto")
        if key_type not in ("auto", "hmac", "ed25519", "rsa"):
            raise ConfigError("binance.key_type must be auto, hmac, ed25519 or rsa")
        mode = data.get("account_mode", "auto")
        if mode not in BINANCE_ACCOUNT_MODES:
            raise ConfigError("binance.account_mode must be " + ", ".join(BINANCE_ACCOUNT_MODES))
        interval = data.get("sync_interval_seconds", 900)
        if type(interval) is not int or (interval != 0 and not 60 <= interval <= 86400):
            raise ConfigError("binance.sync_interval_seconds must be 0 or between 60 and 86400")
        discover = data.get("discover_symbols", True)
        if type(discover) is not bool:
            raise ConfigError("binance.discover_symbols must be a boolean")
        return cls(
            markets=tuple(markets),
            history_days=days,
            key_type=key_type,
            account_mode=mode,
            sync_interval_seconds=interval,
            discover_symbols=discover,
            **symbols,
        )


@dataclass(frozen=True)
class FlexSettings:
    query_id: str
    history_days: int = 365

    @classmethod
    def load(cls, data):
        if not isinstance(data, dict) or data.keys() - {"query_id", "history_days"}:
            raise ConfigError("unknown IBKR Flex settings; keep the token in .env.local")
        query = data.get("query_id")
        if not isinstance(query, str) or not re.fullmatch(r"[0-9]{1,32}", query):
            raise ConfigError("flex.query_id must be a numeric string")
        days = data.get("history_days", 365)
        if type(days) is not int or not 1 <= days <= 365:
            raise ConfigError("flex.history_days must be between 1 and 365")
        return cls(query, days)


def default_config() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "folio/config.toml"


def default_state() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "folio"


@dataclass(frozen=True)
class Connection:
    id: str
    provider: str
    ibkr_config: Path | None = None
    credential_adapter: bool = False
    min_sync_seconds: int = 300
    max_pages: int = 100
    binance: BinanceSettings | None = None
    gateway: GatewaySettings | None = None
    flex: FlexSettings | None = None

    @property
    def resources(self) -> tuple[str, ...]:
        return (*RESOURCES[self.provider], *(("cash-transactions",) if self.flex else ()))

    @property
    def live_resources(self) -> tuple[str, ...]:
        extra = {
            "binance": ("orders",),
            "ibkr": ("options", "option-chains", "volatility-history", "trades"),
        }
        return (*(r for r in self.resources if r != "interest"), *extra.get(self.provider, ()))


@dataclass(frozen=True)
class Settings:
    state_dir: Path
    connections: tuple[Connection, ...]
    port: int = 8080
    chromium: str | None = None
    zond_socket: Path | None = None
    config_path: Path | None = None

    @classmethod
    def load(cls, path: Path) -> Settings:
        path = path.expanduser().resolve()
        with path.open("rb") as stream:
            data = tomllib.load(stream)
        return cls.from_data(data, path)

    @classmethod
    def from_data(cls, data: dict, path: Path) -> Settings:
        path = path.expanduser().resolve()
        unknown = data.keys() - {"server", "storage", "browser", "connections", "zond"}
        if unknown:
            raise ConfigError(f"unknown Folio configuration sections: {', '.join(sorted(unknown))}")
        for section in ("server", "storage", "browser", "connections", "zond"):
            if not isinstance(data.get(section, {}), dict):
                raise ConfigError(f"{section} must be a table")
        for section, allowed in (
            ("server", {"port", "host"}),
            ("storage", {"path"}),
            ("browser", {"executable"}),
            ("zond", {"socket"}),
        ):
            if data.get(section, {}).keys() - allowed:
                raise ConfigError(f"unknown settings in {section}")
        server = data.get("server", {})
        if server.get("host", "127.0.0.1") != "127.0.0.1":
            raise ConfigError("Folio currently binds only to 127.0.0.1")
        port = server.get("port", 8080)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ConfigError("server.port must be between 1 and 65535")
        state = Path(data.get("storage", {}).get("path", default_state())).expanduser()
        if not state.is_absolute():
            state = path.parent / state
        connections = []
        for name, item in data.get("connections", {}).items():
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name):
                raise ConfigError(f"invalid connection name: {name}")
            if not isinstance(item, dict) or item.keys() - {
                "provider",
                "ibkr_config",
                "credential_adapter",
                "min_sync_seconds",
                "max_pages",
                "binance",
                "gateway",
                "flex",
            }:
                raise ConfigError(f"unknown configuration for connection {name}")
            provider = item.get("provider")
            if provider not in RESOURCES:
                raise ConfigError(f"unknown provider for {name}")
            if "binance" in item and provider != "binance":
                raise ConfigError("binance settings require the Binance provider")
            if "gateway" in item and provider != "ibkr":
                raise ConfigError("gateway settings require the IBKR provider")
            if "flex" in item and provider != "ibkr":
                raise ConfigError("flex settings require the IBKR provider")
            flex = FlexSettings.load(item["flex"]) if "flex" in item else None
            gateway = GatewaySettings.load(item["gateway"], path) if "gateway" in item else None
            binance = (
                BinanceSettings.load(item.get("binance", {})) if provider == "binance" else None
            )
            ibkr_config = None
            if provider == "ibkr":
                if "ibkr_config" not in item:
                    raise ConfigError(
                        f"{name} needs ibkr_config pointing to its IBKR configuration"
                    )
                ibkr_config = Path(item["ibkr_config"]).expanduser()
                if not ibkr_config.is_absolute():
                    ibkr_config = path.parent / ibkr_config
                IbkrSettings.load(ibkr_config)
            for key, default, low, high in (
                ("min_sync_seconds", 300, 1, 86400),
                ("max_pages", 100, 1, 1000),
            ):
                value = item.get(key, default)
                if type(value) is not int or not low <= value <= high:
                    raise ConfigError(f"{name}.{key} must be between {low} and {high}")
            broker = item.get("credential_adapter", False)
            if type(broker) is not bool:
                raise ConfigError("credential_adapter must be a boolean")
            if broker and provider == "ibkr" and gateway is None:
                raise ConfigError("IBKR credential_adapter requires an on-demand gateway")
            connections.append(
                Connection(
                    name,
                    provider,
                    ibkr_config,
                    broker,
                    item.get("min_sync_seconds", 300),
                    item.get("max_pages", 100),
                    binance,
                    gateway,
                    flex,
                )
            )
        managed_ports, managed_settings = set(), set()
        for connection in connections:
            if connection.gateway is not None:
                api_port = IbkrSettings.load(connection.ibkr_config).tws.port
                directory = connection.gateway.settings_dir
                if api_port == port:
                    raise ConfigError("IB Gateway API and Folio HTTP need different ports")
                if api_port in managed_ports or directory in managed_settings:
                    raise ConfigError(
                        "only one connection may launch a Gateway per port/settings_dir"
                    )
                managed_ports.add(api_port)
                managed_settings.add(directory)
        if not connections:
            raise ConfigError("configure at least one [connections.NAME]")
        chromium = data.get("browser", {}).get("executable")
        if chromium is not None and (not isinstance(chromium, str) or not Path(chromium).is_file()):
            raise ConfigError("browser.executable must name an installed Chromium executable")
        zond_socket = data.get("zond", {}).get("socket")
        if zond_socket is not None:
            if not isinstance(zond_socket, str) or not Path(zond_socket).is_absolute():
                raise ConfigError("zond.socket must be an absolute credential socket path")
            zond_socket = Path(zond_socket)
        return cls(state.resolve(), tuple(connections), port, chromium, zond_socket, path)

    def connection(self, name: str) -> Connection:
        for connection in self.connections:
            if connection.id == name:
                return connection
        raise ConfigError(f"unknown connection: {name}")
