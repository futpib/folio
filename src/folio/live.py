"""Named provider snapshots and history pages; callers own pagination and interpretation."""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ibkr_tws_http.models import (
    ContractSpec,
    MarketDataType,
    OptionChainSnapshotRequest,
    OptionChainsRequest,
    PortfolioOptionSnapshotRequest,
    VolatilityHistoryRequest,
)

from .binance import ACCOUNT_TYPES, DAY, endpoint, rows
from .calls import CallRequest
from .models import SchemaChanged
from .providers import BOG_ACCOUNTS, WOLT_ORDERS

AccountMode = Literal["auto", "classic", "portfolio", "portfolio_pro", "portfolio_pro_span"]


class OptionFilters(BaseModel):
    expiration: str | None = Field(default=None, pattern=r"^\d{8}$")
    exchange: str | None = Field(default=None, min_length=1, max_length=32)
    currency: str | None = Field(default=None, min_length=3, max_length=8)
    underlying_con_id: int | None = Field(default=None, ge=1)
    market_data_type: MarketDataType | None = None
    strike_min: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    strike_max: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    max_contracts: int | None = Field(default=None, ge=1, le=40)
    max_concurrency: int | None = Field(default=None, ge=1, le=40)
    timeout_seconds: float | None = Field(default=None, ge=1, le=120, allow_inf_nan=False)

    @field_validator("expiration")
    @classmethod
    def valid_expiration(cls, value):
        if value is not None:
            datetime.strptime(value, "%Y%m%d")
        return value


class LiveReadRequest(OptionFilters):
    model_config = ConfigDict(extra="forbid")
    limit: int = Field(default=100, ge=1, le=1000)
    market: Literal["spot", "usdm", "coinm", "portfolio"] | None = None
    symbol: str | None = Field(default=None, pattern=r"^[A-Z0-9_./ -]{1,40}$")
    since: datetime | None = None
    until: datetime | None = None
    from_id: int | None = Field(default=None, ge=0, le=9223372036854775807)
    page: int | None = Field(default=None, ge=1)
    cursor: str | None = Field(default=None, max_length=4096)
    account_mode: AccountMode = "auto"
    duration: str | None = Field(default=None, pattern=r"^[1-9][0-9]* [DWMY]$", max_length=32)
    direction: Literal["deposit", "withdrawal", "other"] | None = None

    @model_validator(mode="after")
    def validate_range(self):
        for key in ("since", "until"):
            if value := getattr(self, key):
                value = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
                setattr(self, key, value)
        if self.since and self.until and self.since >= self.until:
            raise ValueError("--until must be after --since (the upper bound is exclusive)")
        if self.from_id is not None and (self.since or self.until):
            raise ValueError("--from-id cannot be combined with date bounds")
        return self


def payload(result):
    try:
        return json.loads(result.body, parse_float=str)
    except ValueError:
        raise SchemaChanged("Provider did not return JSON for the live resource.") from None


def failure(result, body, *, purpose=None):
    bad_code = isinstance(body, dict) and type(body.get("code")) is int and body["code"] < 0
    if not 200 <= result.status < 300 or bad_code:
        return {
            "status": result.status,
            "ok": False,
            "error": body,
            **({"purpose": purpose} if purpose else {}),
            "items": [],
            "next_cursor": None,
        }
    return None


def page(result, body, items, *, next_cursor=None, limit=None, **scope):
    if not isinstance(items, list):
        raise SchemaChanged("Provider returned an unexpected live resource format.")
    return {
        "source": "live",
        "status": result.status,
        "ok": True,
        "observed_at": time.time(),
        "items": items,
        "next_cursor": next_cursor,
        "page_full": len(items) == limit if limit is not None else None,
        "scope": scope,
    }


async def read_live(connector, connection, resource, spec, *, mode_hint=None):
    if resource not in connection.live_resources:
        raise ValueError("resource is not supported by this connection")
    if spec.direction is not None and resource != "cash-transactions":
        raise ValueError("--direction requires IBKR cash-transactions")
    option_filters = spec.model_dump(
        mode="json", include=set(OptionFilters.model_fields), exclude_none=True
    )
    if connection.provider == "ibkr":
        return await ibkr_read(connector, resource, spec, option_filters)
    if spec.duration is not None:
        raise ValueError("--duration requires an IBKR volatility-history read")
    if option_filters:
        raise ValueError("option filters require an IBKR options or option-chains read")
    if connection.provider == "binance":
        if spec.symbol and not re.fullmatch(r"[A-Z0-9_]{1,40}", spec.symbol):
            raise ValueError("invalid Binance symbol")
        return await binance_read(connector, connection, resource, spec, mode_hint=mode_hint)
    if any(
        (
            spec.market,
            spec.symbol,
            spec.from_id is not None,
            spec.page is not None,
            spec.account_mode != "auto",
        )
    ):
        raise ValueError("market, symbol, from-id, page and account-mode are Binance filters")
    return await browser_read(connector, connection, resource, spec)


async def ibkr_read(connector, resource, spec, filters):
    if (
        spec.market
        or spec.from_id is not None
        or spec.page is not None
        or spec.account_mode != "auto"
    ):
        raise ValueError("market, from-id, page and account-mode are Binance filters")
    if spec.limit != 100:
        raise ValueError("IBKR reads do not expose a provider page-size filter")
    if resource == "cash-transactions":
        if spec.symbol or filters or spec.duration or spec.cursor:
            raise ValueError("IBKR cash history accepts only --since, --until and --direction")
        return await connector.flex.read(spec)
    if spec.symbol and (len(spec.symbol) > 32 or not spec.symbol.strip()):
        raise ValueError("IBKR symbols must contain 1-32 characters")
    if resource == "volatility-history":
        return await ibkr_volatility_history(connector, spec, filters)
    if spec.duration is not None:
        raise ValueError("--duration requires an IBKR volatility-history read")
    if spec.since or spec.until or spec.cursor:
        raise ValueError("IBKR live snapshots do not support history filters")
    if resource == "trades":
        if filters:
            raise ValueError("IBKR trades do not accept option quote filters")
        result = await connector.call(
            CallRequest(
                endpoint="/v1/executions",
                params=[("symbol", spec.symbol)] if spec.symbol else [],
            )
        )
        body = payload(result)
        return failure(result, body) or page(
            result,
            body,
            body,
            symbol=spec.symbol,
            coverage="executions available to the connected TWS API client",
            history_complete=False,
            commissions_included=False,
            time_format="IBKR server time, preserved as supplied",
        )
    if resource == "option-chains":
        return await ibkr_option_chains(connector, spec, filters)
    if resource == "options":
        if bool(spec.symbol) != bool(spec.expiration):
            raise ValueError("chain quotes require both --symbol and --expiration")
        if spec.symbol:
            request = OptionChainSnapshotRequest(symbol=spec.symbol, **filters)
            route, selection = "options/chain-snapshot", "chain"
        else:
            request = PortfolioOptionSnapshotRequest(**filters)
            route, selection = "options/portfolio-snapshot", "portfolio"
        params = request.model_dump(mode="json", exclude_none=True)
        result = await connector.call(
            CallRequest(endpoint=f"/v1/{route}", params=[(k, str(v)) for k, v in params.items()])
        )
        body = payload(result)
        if error := failure(result, body):
            return error
        if not isinstance(body, dict) or not isinstance(body.get("quotes"), list):
            raise SchemaChanged("IBKR option snapshot format changed.")
        return {
            **page(result, body, body["quotes"], selection=selection, filters=params),
            "summary": {key: value for key, value in body.items() if key != "quotes"},
        }
    if spec.symbol or filters:
        raise ValueError("symbol and option filters require options or option-chains")
    route = {"accounts": "accounts", "balances": "account-summary", "positions": "positions"}[
        resource
    ]
    result = await connector.call(CallRequest(endpoint=f"/v1/{route}"))
    body = payload(result)
    return failure(result, body) or page(result, body, body)


async def ibkr_volatility_history(connector, spec, filters):
    if not spec.symbol:
        raise ValueError("volatility-history requires --symbol")
    if spec.since or spec.cursor:
        raise ValueError("volatility-history uses --duration and --until, not --since or --cursor")
    if filters.keys() - {"underlying_con_id", "exchange", "currency"}:
        raise ValueError("volatility-history does not accept option quote filters")
    request = VolatilityHistoryRequest(
        contract=ContractSpec(
            symbol=spec.symbol,
            con_id=spec.underlying_con_id,
            exchange=spec.exchange or "SMART",
            currency=spec.currency or "USD",
        ),
        duration=spec.duration or "1 M",
        end=spec.until,
    )
    result = await connector.call(
        CallRequest(
            endpoint="/v1/volatility/history", method="POST", body=request.model_dump_json()
        )
    )
    body = payload(result)
    if error := failure(result, body):
        return error
    keys = ("implied_volatility", "historical_volatility")
    if not isinstance(body, dict) or any(
        not isinstance(body.get(key), dict) or not isinstance(body[key].get("bars"), list)
        for key in keys
    ):
        raise SchemaChanged("IBKR volatility history format changed.")
    return {
        **page(
            result,
            body,
            [body[key] for key in keys],
            filters=request.model_dump(mode="json", exclude_none=True),
        ),
        "summary": {key: value for key, value in body.items() if key not in keys},
    }


async def ibkr_option_chains(connector, spec, filters):
    if not spec.symbol:
        raise ValueError("option-chains requires --symbol")
    if filters.keys() - {"underlying_con_id", "exchange", "currency"}:
        raise ValueError(
            "quote filters require options; option-chains lists expirations and strikes"
        )
    result = await connector.call(
        CallRequest(endpoint="/v1/contracts/search", params=[("pattern", spec.symbol)])
    )
    body = payload(result)
    if error := failure(result, body, purpose="underlying"):
        return error
    try:
        candidates = {
            row["contract"]["con_id"]: row["contract"]
            for row in body
            if row["contract"]["symbol"] == spec.symbol
            and row["contract"]["sec_type"] in {"STK", "IND"}
            and "OPT" in row["derivative_security_types"]
            and (spec.currency is None or row["contract"]["currency"] == spec.currency.upper())
            and (
                spec.underlying_con_id is None
                or row["contract"]["con_id"] == spec.underlying_con_id
            )
        }
    except (KeyError, TypeError):
        raise SchemaChanged("IBKR underlying search format changed.") from None
    if not candidates:
        raise ValueError(
            "no exposed optionable underlying matches the requested symbol and filters"
        )
    if len(candidates) != 1:
        raise ValueError("ambiguous underlying; specify --underlying-con-id or --currency")
    underlying = next(iter(candidates.values()))
    request = OptionChainsRequest(
        underlying_symbol=spec.symbol,
        underlying_con_id=underlying["con_id"],
        underlying_security_type=underlying["sec_type"],
        exchange=spec.exchange or "",
    )
    result = await connector.call(
        CallRequest(
            endpoint="/v1/options/chains",
            params=[(k, str(v)) for k, v in request.model_dump().items()],
        )
    )
    body = payload(result)
    return failure(result, body) or page(
        result, body, body, underlying=underlying, filters={"symbol": spec.symbol, **filters}
    )


async def binance_read(connector, connection, resource, spec, *, mode_hint=None):
    market = spec.market
    if market is None:
        raise ValueError("Binance live reads require --market spot, usdm, coinm or portfolio")
    if resource == "orders" and market != "usdm":
        raise ValueError("Binance live orders currently support --market usdm")
    if spec.cursor is not None:
        raise ValueError("Binance uses --from-id for trades or --page for income")
    if market == "spot" and resource not in {"accounts", "balances", "trades"}:
        raise ValueError("Spot supports live accounts, balances and trades")
    if market == "portfolio" and resource not in {"accounts", "balances"}:
        raise ValueError("Unified Portfolio supports live accounts and balances")
    if resource == "trades" and not spec.symbol:
        raise ValueError("live trades require --symbol")
    if resource != "trades" and spec.from_id is not None:
        raise ValueError("--from-id applies to trades")
    if resource != "income" and spec.page is not None:
        raise ValueError("--page applies to income")
    if resource not in {"trades", "income"} and (spec.since or spec.until):
        raise ValueError("date bounds apply to trades and income")
    if resource not in {"trades", "income"} and spec.limit != 100:
        raise ValueError("Binance snapshots do not expose a provider page-size filter")
    if resource in {"trades", "income"} and bool(spec.since) != bool(spec.until):
        raise ValueError("provide both --since and --until for a fixed history window")
    if resource == "trades" and spec.since:
        maximum = DAY if market == "spot" else 7 * DAY
        if (spec.until - spec.since).total_seconds() * 1000 > maximum:
            raise ValueError("trade windows are at most one day for Spot or seven days for Futures")
    if spec.symbol and (
        resource not in {"trades", "positions", "income", "orders"} or market == "portfolio"
    ):
        raise ValueError("--symbol applies to trades, positions, income and orders")
    mode = (
        spec.account_mode
        if spec.account_mode != "auto"
        else connection.binance.account_mode
        if connection.binance
        else "auto"
    )
    params = {}
    if spec.symbol:
        params["symbol"] = spec.symbol
    if spec.since:
        params.update(
            startTime=int(spec.since.timestamp() * 1000),
            endTime=int(spec.until.timestamp() * 1000) - 1,
        )
    if resource in {"trades", "income"}:
        params["limit"] = spec.limit
    if resource == "trades" and not spec.since:
        params["fromId"] = spec.from_id if spec.from_id is not None else 0
    if resource == "income":
        params["page"] = spec.page or 1
    operation = {
        "accounts": "account",
        "balances": "balances" if market == "portfolio" else "account",
    }.get(resource, resource)

    mode_error = None
    orders_result = None

    async def single(client):
        nonlocal mode, mode_error, orders_result
        if mode == "auto":
            if market == "spot":
                mode = "classic"
            elif (
                mode_hint
                and hashlib.sha256(connector.credentials.key.encode()).hexdigest() == mode_hint[0]
            ):
                mode = mode_hint[1]
            else:
                probe = await connector.call(
                    CallRequest(endpoint=endpoint("portfolio_pro", "account")), client=client
                )
                metadata = payload(probe)
                if isinstance(metadata, dict) and metadata.get("code") == -21001:
                    mode = "classic"
                elif error := failure(probe, metadata, purpose="account_mode"):
                    error["hint"] = (
                        "Set --account-mode to select the known mode without a metadata lookup."
                    )
                    mode_error = error
                    return probe
                else:
                    try:
                        mode = ACCOUNT_TYPES[metadata["accountType"]]
                    except (KeyError, TypeError):
                        raise SchemaChanged("Binance returned an unknown account mode.") from None
        if market == "portfolio" and mode == "classic":
            raise ValueError("this account has no unified Portfolio market")
        if resource == "orders":
            result, orders_result = await binance_orders(connector, client, mode, params)
            return result
        api_market = (
            ("portfolio" if mode == "portfolio" else "portfolio_pro")
            if market == "portfolio"
            else market
        )
        selected = (
            "span_account"
            if market == "portfolio" and mode == "portfolio_pro_span" and resource == "accounts"
            else operation
        )
        result = await connector.call(
            CallRequest(
                endpoint=endpoint(
                    api_market, selected, "portfolio" if mode == "portfolio" else "classic"
                ),
                params=[(k, str(v)) for k, v in params.items()],
            ),
            client=client,
        )
        return result

    # Keep the credential challenge open until the requested read succeeds or fails.
    result = await connector.authenticated(single)
    if mode_error is not None:
        return mode_error
    if orders_result is not None:
        return orders_result
    body = payload(result)
    if error := failure(result, body):
        return error
    if resource == "balances" and market != "portfolio":
        try:
            items = body["balances" if market == "spot" else "assets"]
        except (KeyError, TypeError):
            raise SchemaChanged("Binance balance response format changed.") from None
    else:
        items = [body] if resource == "accounts" else body
    next_cursor = None
    if resource == "trades" and items and "fromId" in params:
        try:
            next_cursor = {"from_id": max(int(row["id"]) for row in items) + 1}
        except (KeyError, TypeError, ValueError):
            raise SchemaChanged("Binance trade cursor is missing or invalid.") from None
    elif resource == "income" and isinstance(items, list) and len(items) == spec.limit:
        next_cursor = {"page": params["page"] + 1}
    return page(
        result,
        body,
        items,
        next_cursor=next_cursor,
        limit=spec.limit if resource in {"trades", "income"} else None,
        market=market,
        account_mode=mode,
        filters={k: v for k, v in params.items() if k != "limit"},
        pagination="trade_id"
        if "fromId" in params
        else "time_window"
        if resource == "trades"
        else "page"
        if resource == "income"
        else "snapshot",
    )


async def binance_orders(connector, client, mode, params):
    items, counts = [], {}
    for kind, operation in (("regular", "orders"), ("conditional", "conditional_orders")):
        result = await connector.call(
            CallRequest(
                endpoint=endpoint(
                    "usdm", operation, "portfolio" if mode == "portfolio" else "classic"
                ),
                params=[(k, str(v)) for k, v in params.items()],
            ),
            client=client,
        )
        body = payload(result)
        if error := failure(result, body, purpose=f"{kind}_orders"):
            return result, error
        native = rows(body)
        counts[kind] = len(native)
        items.extend(native)
    return result, page(
        result,
        body,
        items,
        market="usdm",
        account_mode=mode,
        filters=params,
        pagination="snapshot",
        order_counts=counts,
    )


async def browser_read(connector, connection, resource, spec):
    provider = connection.provider
    if provider == "wolt":
        if spec.since or spec.until:
            raise ValueError("Wolt does not expose date-bound filters on this history endpoint")
        if spec.limit != 100:
            raise ValueError("Wolt controls its native page size")
        endpoint_path, params = WOLT_ORDERS, {}
        if spec.cursor:
            params["page_token"] = spec.cursor
    elif resource in {"accounts", "balances"}:
        if spec.since or spec.until or spec.cursor:
            raise ValueError("account snapshots do not support history filters")
        if spec.limit != 100:
            raise ValueError("account snapshots do not expose a provider page-size filter")
        endpoint_path, params = "/rest/rb", {"serviceId": BOG_ACCOUNTS}
    else:
        endpoint_path, params = "/rest/transactional/statements", {"limit": str(spec.limit)}
        if spec.cursor:
            params["searchAndSort"] = spec.cursor
        for name, key in (
            ("since", "operationDateTimeLowerBound"),
            ("until", "operationDateTimeUpperBound"),
        ):
            if value := getattr(spec, name):
                params[key] = value.isoformat()
    result = await connector.call(CallRequest(endpoint=endpoint_path, params=list(params.items())))
    body = payload(result)
    if error := failure(result, body):
        return error
    if provider == "bog" and isinstance(body, dict) and body.get("code") == 20:
        return {
            "status": result.status,
            "ok": False,
            "error": body,
            "items": [],
            "next_cursor": None,
        }
    try:
        items = (
            body["orders"]
            if provider == "wolt"
            else [body]
            if resource in {"accounts", "balances"}
            else body["data"]
        )
        cursor = (
            body.get("next_page_token")
            if provider == "wolt"
            else ",".join(map(str, items[-1]["sort"]))
            if resource == "transactions" and len(items) == spec.limit
            else None
        )
    except (KeyError, TypeError, IndexError):
        raise SchemaChanged("Browser provider live response format changed.") from None
    return page(
        result,
        body,
        items,
        next_cursor={"cursor": cursor} if cursor else None,
        limit=spec.limit if resource == "transactions" else None,
    )
