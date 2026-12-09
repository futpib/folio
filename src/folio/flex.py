"""IBKR Activity Flex cash history, independent of the trading Gateway session."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

import httpx

from ibkr_tws_http.policy import ExposurePolicy

from . import __version__
from .calls import MAX_BODY
from .credentials import CredentialFileError, read_credentials
from .models import ConnectorError, LoginRequired, RateLimited, Record, SchemaChanged, money
from .observability import RequestLog

BASE = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService"
PENDING = {1001, 1004, 1005, 1006, 1007, 1008, 1009, 1019, 1021}
ERRORS = {
    1003: "IBKR Flex statement is unavailable for this period.",
    1010: "Convert the query to an Activity Flex query in IBKR Client Portal.",
    1011: "Enable Flex Web Service in IBKR Client Portal.",
    1012: "IBKR Flex token expired; update it with 'folio credentials ibkr-flex'.",
    1013: "IBKR Flex token IP restriction rejected this host.",
    1014: "IBKR Flex query ID is invalid; check flex.query_id.",
    1015: "IBKR Flex token is invalid; update it with 'folio credentials ibkr-flex'.",
    1016: "IBKR Flex account is invalid.",
    1017: "IBKR Flex report reference is invalid; request a new report.",
    1020: "IBKR Flex rejected the report request.",
}
NEXT_REQUEST: dict[str, float] = {}


class FlexLogFilter(logging.Filter):
    def filter(self, record):
        # HTTPX's INFO message contains the query-string token; RequestLog supplies safe metadata.
        return not (
            isinstance(record.args, tuple)
            and any(
                isinstance(value, httpx.URL) and str(value).startswith(BASE + "/")
                for value in record.args
            )
        )


logging.getLogger("httpx").addFilter(FlexLogFilter())


def xml(body: bytes):
    try:
        source = body.decode("utf-8-sig")
        if "<!DOCTYPE" in source.upper() or "<!ENTITY" in source.upper():
            raise ValueError
        return ET.fromstring(source)
    except (UnicodeError, ValueError, ET.ParseError):
        raise SchemaChanged("IBKR Flex must return XML without DTDs or entities.") from None


def report_date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise SchemaChanged("IBKR Flex returned an invalid report date.") from None


def transaction_time(value):
    for fmt in (
        "%Y%m%d;%H%M%S",
        "%Y%m%d;%H:%M:%S",
        "%Y-%m-%d;%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y%m%d",
        "%Y-%m-%d",
    ):
        try:
            return datetime.strptime(value, fmt).isoformat()
        except ValueError:
            pass
    raise SchemaChanged("Use yyyyMMdd and HHmmss with ';' in the Flex query date/time settings.")


def date_bounds(since, until):
    if bool(since) != bool(until):
        raise ValueError("IBKR cash history requires both --since and --until, or neither")
    if since is None:
        return None, None
    if any((v.hour, v.minute, v.second, v.microsecond) != (0, 0, 0, 0) for v in (since, until)):
        raise ValueError("IBKR Flex bounds must be whole dates (YYYY-MM-DD)")
    start, end = since.date(), until.date()
    if not 1 <= (end - start).days <= 365:
        raise ValueError("IBKR Flex requests cover at most 365 days; --until is exclusive")
    return start, end


@dataclass
class CashReport:
    records: list[Record]
    statements: list[dict]
    account_identity: str

    @property
    def coverage(self):
        return "IBKR Flex report coverage (not lifetime history): " + json.dumps(self.statements)


def parse_report(root, exposure):
    if root.tag != "FlexQueryResponse":
        raise SchemaChanged("Select XML output for the IBKR Activity Flex query.")
    statements = root.find("FlexStatements")
    if statements is None or not len(statements):
        raise SchemaChanged("IBKR Flex returned no account statements; coverage is unknown.")
    if statements.get("count", str(len(statements))) != str(len(statements)):
        raise SchemaChanged("IBKR Flex statement count does not match the report.")
    policy = ExposurePolicy(exposure)
    accounts = {node.get("accountId", "") for node in statements}
    records, coverage, allowed = {}, [], set()
    for statement in statements:
        account = statement.get("accountId")
        if statement.tag != "FlexStatement" or not account:
            raise SchemaChanged("IBKR Flex statement is missing its account identity.")
        if exposure.allowed_accounts and account not in exposure.allowed_accounts:
            continue
        allowed.add(account)
        start, end = report_date(statement.get("fromDate")), report_date(statement.get("toDate"))
        if end < start:
            raise SchemaChanged("IBKR Flex returned a reversed report period.")
        account_key = hashlib.sha256(account.encode()).hexdigest()
        period = {
            "account": policy.public_account(account),
            "account_key": account_key,
            "from_date": start.isoformat(),
            "to_date": end.isoformat(),
            "to_date_inclusive": True,
            "generated_at": statement.get("whenGenerated"),
        }
        coverage.append(period)
        sections = statement.findall("CashTransactions")
        if len(sections) != 1:
            raise SchemaChanged("Include Cash Transactions with Detail in the Activity Flex query.")
        if len(sections[0]) and not any(
            node.get("levelOfDetail", "DETAIL") == "DETAIL" for node in sections[0]
        ):
            raise SchemaChanged("Select Detail, not only Summary, for Flex Cash Transactions.")
        for node in sections[0]:
            if node.tag != "CashTransaction":
                raise SchemaChanged("IBKR Flex cash transaction format changed.")
            row = node.attrib
            if row.get("levelOfDetail", "DETAIL") != "DETAIL":
                continue
            if row.get("accountId", account) != account:
                raise SchemaChanged(
                    "IBKR Flex cash transaction account does not match its statement."
                )
            if any(
                not row.get(key)
                for key in ("transactionID", "dateTime", "amount", "currency", "type")
            ):
                raise SchemaChanged(
                    "Include Transaction ID, Date/Time, Amount, Currency and Type "
                    "in Cash Transactions."
                )
            if len(row["transactionID"]) > 128:
                raise SchemaChanged("IBKR Flex returned an invalid transaction identity.")
            occurred = transaction_time(row["dateTime"])
            amount = money(row["amount"], row["currency"])
            cash_type = re.sub(r"\s+", "", row["type"]).casefold()
            funding = cash_type in {"deposits/withdrawals", "deposits&withdrawals"}
            direction = (
                (
                    "deposit"
                    if Decimal(amount["amount"]) > 0
                    else "withdrawal"
                    if Decimal(amount["amount"]) < 0
                    else "other"
                )
                if funding
                else "other"
            )
            description = row.get("description", "")
            if not exposure.expose_account_ids:
                for raw in sorted(accounts, key=len, reverse=True):
                    if raw:
                        description = description.replace(raw, policy.public_account(raw))
            ident = hashlib.sha256(f"{account}\0{row['transactionID']}".encode()).hexdigest()
            record = Record(
                id=ident,
                resource="cash-transactions",
                occurred_at=occurred,
                data={
                    "provider": "ibkr",
                    "source": "flex",
                    "account": period["account"],
                    "account_key": account_key,
                    "transaction_id": row["transactionID"],
                    "date_time": row["dateTime"],
                    "amount": amount,
                    "type": row["type"],
                    "direction": direction,
                    "description": description,
                    "report_date": row.get("reportDate"),
                    "settle_date": row.get("settleDate"),
                    "report": period,
                },
            )
            if ident in records and records[ident] != record:
                raise SchemaChanged("IBKR Flex returned conflicting rows for one transaction ID.")
            records[ident] = record
    if not allowed:
        raise ConnectorError("No Flex report accounts are allowed by the IBKR exposure policy.")
    return CashReport(
        list(records.values()),
        coverage,
        hashlib.sha256(json.dumps(sorted(allowed)).encode()).hexdigest(),
    )


class FlexClient:
    def __init__(self, settings, exposure, *, transport=None, env_file=None, pace=6.1):
        self.settings, self.exposure = settings, exposure
        self.transport, self.env_file, self.pace = transport, env_file, pace

    async def request(self, client, route, token, params):
        # All connections sharing a token reserve a slot before awaiting; never log its URL.
        if self.pace:
            key = hashlib.sha256(token.encode()).hexdigest()
            now = time.monotonic()
            slot = max(now, NEXT_REQUEST.get(key, now))
            NEXT_REQUEST[key] = slot + self.pace
            await asyncio.sleep(slot - now)
        with RequestLog("GET", f"{BASE}/{route}") as log:
            try:
                async with client.stream(
                    "GET", f"{BASE}/{route}", params={"t": token, "v": "3", **params}
                ) as response:
                    if response.status_code == 429:
                        raise RateLimited(60)
                    if response.status_code != 200:
                        raise ConnectorError("IBKR Flex HTTP request failed; check connectivity.")
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_BODY:
                            raise ConnectorError(
                                "IBKR Flex report exceeds 16 MiB; request a shorter period."
                            )
                    root = xml(bytes(body))
                    code = root.findtext("ErrorCode", "")
                    log.finish(
                        status=response.status_code,
                        code=int(code) if code.isdigit() and len(code) <= 6 else None,
                    )
                    return root
            except httpx.HTTPError:
                raise ConnectorError(
                    "IBKR Flex request failed; check connectivity and retry."
                ) from None

    async def fetch(self, since=None, until=None):
        start, end = date_bounds(since, until)
        try:
            token = read_credentials("ibkr-flex", self.env_file).get("token")
        except CredentialFileError:
            raise LoginRequired(
                "Cannot read IBKR Flex credentials; check .env.local permissions."
            ) from None
        if not token:
            raise LoginRequired(
                "Save the Flex token with 'folio credentials ibkr-flex' on the Folio host."
            )
        params = {"q": self.settings.query_id}
        if start is not None:
            params.update(
                fd=start.strftime("%Y%m%d"), td=(end - timedelta(days=1)).strftime("%Y%m%d")
            )
        else:
            params["p"] = str(self.settings.history_days)
        try:
            async with (
                asyncio.timeout(120),
                httpx.AsyncClient(
                    transport=self.transport,
                    trust_env=False,
                    follow_redirects=False,
                    timeout=30,
                    headers={"User-Agent": f"Folio/{__version__}", "Accept": "application/xml"},
                ) as client,
            ):
                root = await self.request(client, "SendRequest", token, params)
                self.check(root)
                reference = root.findtext("ReferenceCode", "")
                if (
                    root.tag != "FlexStatementResponse"
                    or root.findtext("Status") != "Success"
                    or not re.fullmatch(r"[0-9]{1,64}", reference)
                ):
                    raise SchemaChanged("IBKR Flex did not return a valid report reference.")
                # Use the fixed official endpoint, never a response-supplied URL with our token.
                for _ in range(10):
                    root = await self.request(client, "GetStatement", token, {"q": reference})
                    if root.tag == "FlexQueryResponse":
                        return parse_report(root, self.exposure)
                    code = self.check(root, pending=True)
                    if code not in PENDING:
                        raise SchemaChanged("IBKR Flex did not return an Activity report.")
                raise ConnectorError("IBKR Flex report is still generating; retry shortly.")
        except TimeoutError:
            raise ConnectorError("IBKR Flex report timed out; retry shortly.") from None

    @staticmethod
    def check(root, *, pending=False):
        raw = root.findtext("ErrorCode", "")
        code = int(raw) if raw.isdigit() and len(raw) <= 6 else None
        if code == 1018:
            raise RateLimited(60)
        if pending and code in PENDING:
            return code
        if code is not None or root.findtext("Status") == "Fail":
            message = ERRORS.get(code, "IBKR Flex could not generate the report; retry shortly.")
            error = LoginRequired if code in {1011, 1012, 1013, 1015} else ConnectorError
            raise error(message)
        return code

    async def read(self, spec):
        start, end = date_bounds(spec.since, spec.until)
        report = await self.fetch(spec.since, spec.until)
        rows = sorted(report.records, key=lambda row: (row.occurred_at, row.id))
        items = [
            {"id": row.id, "occurred_at": row.occurred_at, **row.data}
            for row in rows
            if (spec.direction is None or row.data["direction"] == spec.direction)
            and (start is None or start.isoformat() <= row.occurred_at[:10] < end.isoformat())
        ]
        return {
            "source": "live",
            "status": 200,
            "ok": True,
            "observed_at": time.time(),
            "items": items,
            "next_cursor": None,
            "page_full": None,
            "scope": {
                "source": "flex",
                "history_complete": False,
                "statements": report.statements,
                "direction": spec.direction,
                "requested_since": start,
                "requested_until": end,
                "time_format": "IBKR report local time; timezone not supplied",
                "coverage": "Full downloaded report, filtered locally; query selections govern "
                "coverage. Pending deposits may be absent.",
            },
        }
