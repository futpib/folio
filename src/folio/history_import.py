"""Strict imports of Binance native history and CSV exports with stable source IDs."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import time
from datetime import UTC, datetime

from .binance import income_record, rows, trade_record
from .history import Archive, interest_record
from .models import SchemaChanged

# CSV headings vary between API downloads and the web export. Unknown columns
# remain in source_csv; ambiguous/missing transaction identifiers are rejected.
ALIASES = {
    "time": ("time", "timestamp", "dateutc", "timeutc", "datetimeutc"),
    "symbol": ("symbol", "contract", "pair"),
    "id": ("id", "tradeid"),
    "orderId": ("orderid",),
    "price": ("price",),
    "qty": ("qty", "quantity", "executed"),
    "commission": ("commission", "fee"),
    "commissionAsset": ("commissionasset", "feeasset", "feecoin"),
    "realizedPnl": ("realizedpnl", "realizedprofit"),
    "positionSide": ("positionside",),
    "side": ("side",),
    "buyer": ("buyer", "isbuyer"),
    "incomeType": ("incometype", "type"),
    "income": ("income", "amount"),
    "asset": ("asset", "coin"),
    "tranId": ("tranid", "transactionid"),
    "tradeId": ("tradeid",),
    "info": ("info",),
    "txId": ("txid", "transactionid"),
    "interestAccuredTime": ("interestaccuredtime", "interestaccruedtime", "dateutc", "timeutc"),
    "interest": ("interest",),
}


def csv_row(original, resource):
    normalized = {re.sub(r"[^a-z0-9]", "", k.lower()): v for k, v in original.items()}
    result = {}
    for key, aliases in ALIASES.items():
        values = {normalized[a] for a in aliases if normalized.get(a) not in (None, "")}
        if len(values) > 1:
            raise ValueError(f"ambiguous CSV columns for {key}")
        if values:
            result[key] = values.pop()
    key = "interestAccuredTime" if resource == "interest" else "time"
    value = result[key]
    if value.isdecimal():
        result[key] = int(value)
    else:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        # Unzoned times are accepted only from headings explicitly specifying UTC.
        if parsed.tzinfo is None:
            if not any(k in normalized for k in ("dateutc", "timeutc", "datetimeutc")):
                raise ValueError("CSV timestamps require an explicit timezone or UTC heading")
            parsed = parsed.replace(tzinfo=UTC)
        result[key] = int(parsed.timestamp() * 1000)
    if resource == "trades":
        if "side" in result:
            side = result.pop("side").upper()
            if side not in {"BUY", "SELL"}:
                raise ValueError("CSV trade side must be BUY or SELL")
            buyer = side == "BUY"
        else:
            value = result["buyer"].lower()
            if value not in {"true", "false", "1", "0"}:
                raise ValueError("CSV buyer flag must be boolean")
            buyer = value in {"true", "1"}
        result["buyer"] = result["isBuyer"] = buyer
    if resource == "income":
        result["incomeType"] = result["incomeType"].upper().replace(" ", "_")
        result.setdefault("symbol", "")
    return result


def import_file(store, connection, path, resource, market, mode, identity):
    if (
        (resource == "income" and market not in {"usdm", "coinm"})
        or (resource == "trades" and market not in {"spot", "usdm", "coinm"})
        or (resource == "interest" and (market != "portfolio" or mode != "portfolio"))
    ):
        raise ValueError("resource, market and account mode do not match")
    if market == "spot" and mode != "classic":
        raise ValueError("Spot history uses --account-mode classic")
    archive = Archive(store, connection)
    archive.select(identity)
    with path.open("rb") as stream:
        data = stream.read(16 * 1024 * 1024 + 1)
    if len(data) > 16 * 1024 * 1024:
        raise ValueError("history imports are limited to 16 MiB per file")
    digest = hashlib.sha256(data).hexdigest()
    body = data.decode("utf-8-sig")
    is_csv = not body.lstrip().startswith(("[", "{"))
    if is_csv:
        source = list(csv.DictReader(io.StringIO(body)))
    else:
        source = json.loads(body, parse_float=str)
        if isinstance(source, dict):
            scope = source.get("scope", {})
            if not isinstance(scope, dict):
                raise ValueError("invalid import scope")
            if (
                source.get("account", identity) != identity
                or source.get("resource", resource) != resource
                or scope.get("market", market) != market
                or scope.get("account_mode", mode) != mode
                or source.get("ok") is False
            ):
                raise ValueError("import metadata does not match the selected account/resource")
            source = source.get("items", source.get("rows"))
    try:
        source = rows(source)
    except SchemaChanged as error:
        raise ValueError("history import requires an array of source records") from error
    converted = []
    for index, raw in enumerate(source, 1):
        try:
            row = csv_row(raw, resource) if is_csv else raw
            item = (
                trade_record(market, row["symbol"], row)
                if resource == "trades"
                else income_record(market, row)
                if resource == "income"
                else interest_record("margin" if "txId" in row else "negative", row)
            )
            item.data["account_mode"] = mode
            if is_csv:
                item.data["source_csv"] = raw
            converted.append(item)
        except (KeyError, TypeError, ValueError, AttributeError, SchemaChanged) as error:
            raise ValueError(
                f"invalid {resource} row {index}; use native fields or documented "
                "CSV headings, with stable IDs and explicit timestamps"
            ) from error
    # Parse the entire file before mutating the archive. API and imported records share IDs.
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute(
            "SELECT 1 FROM history_imports WHERE connection=? AND identity=? AND digest=? "
            "AND resource=? AND market=? AND mode=?",
            (connection, identity, digest, resource, market, mode),
        ).fetchone()
        if not previous:
            archive.save_records(db, converted, replace=False)
            db.execute(
                "INSERT INTO history_imports VALUES (?,?,?,?,?,?,?,?)",
                (connection, identity, digest, resource, market, mode, time.time(), len(converted)),
            )
    return {
        "account": identity,
        "resource": resource,
        "records": len(converted),
        "already_imported": bool(previous),
        "sha256": digest,
        "coverage_certified": False,
        "note": "Imported rows do not prove a complete time interval or account lifetime",
    }
