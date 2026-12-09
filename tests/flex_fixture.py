"""Synthetic Activity Flex reports and the official two-request protocol."""

import xml.etree.ElementTree as ET

import httpx

TOKEN = "fixture-flex-token-not-a-real-secret"


def cash(ident="1", amount="1000.1234567890123456789", **fields):
    return {
        "transactionID": ident,
        "accountId": "U123",
        "dateTime": "20261101;000000",
        "amount": amount,
        "currency": "USD",
        "type": "Deposits/Withdrawals",
        "levelOfDetail": "DETAIL",
        "description": "SWIFT deposit U123",
        **fields,
    }


def report(rows=None, *, account="U123", start="20261101", end="20261130", section=True):
    root = ET.Element("FlexQueryResponse", queryName="Cash history", type="AF")
    statements = ET.SubElement(root, "FlexStatements", count="1")
    statement = ET.SubElement(
        statements,
        "FlexStatement",
        accountId=account,
        fromDate=start,
        toDate=end,
        whenGenerated="20261201;030000",
    )
    if section:
        cash_rows = ET.SubElement(statement, "CashTransactions")
        for row in (
            rows
            if rows is not None
            else [
                cash(),
                cash("2", "-20.50"),
                cash("3", "3.40", type="Dividends"),
            ]
        ):
            ET.SubElement(cash_rows, "CashTransaction", **row)
    return ET.tostring(root)


def error(code):
    return (
        f"<FlexStatementResponse><Status>Fail</Status><ErrorCode>{code}</ErrorCode>"
        f"<ErrorMessage>{TOKEN} private broker error</ErrorMessage></FlexStatementResponse>"
    ).encode()


class FlexApi:
    def __init__(self, body=None, *, pending=0):
        self.body = report() if body is None else body
        self.pending = pending
        self.requests = []

    def handle(self, request):
        self.requests.append(request)
        assert request.url.host == "ndcdyn.interactivebrokers.com"
        assert request.headers["User-Agent"].startswith("Folio/")
        assert request.url.params["t"] == TOKEN
        assert request.url.params["v"] == "3"
        if request.url.path.endswith("/SendRequest"):
            assert request.url.params["q"] == "12345"
            return httpx.Response(
                200,
                content=b"<FlexStatementResponse><Status>Success</Status><ReferenceCode>98765</ReferenceCode><url>https://evil.test/steal</url></FlexStatementResponse>",
            )
        assert request.url.path.endswith("/GetStatement")
        assert request.url.params["q"] == "98765"
        if self.pending:
            self.pending -= 1
            return httpx.Response(200, content=error(1019))
        return httpx.Response(200, content=self.body)
