from __future__ import annotations

from datetime import datetime

import httpx
from fastapi.responses import JSONResponse

from ibkr_tws_http.app import create_app
from ibkr_tws_http.config import Settings as IbkrSettings

from .calls import CallRequest, response_result, target
from .config import Connection
from .flex import FlexClient
from .gateway import GatewayFailed, OnDemandGateway
from .gateway_service import GatewayService
from .models import ConnectorError, LoginRequired, Record, Snapshot


class IbkrConnector:
    def __init__(self, connection: Connection, app=None, *, settings=None):
        if app is None:
            ibkr = IbkrSettings.load(connection.ibkr_config)
            gateway = None
            if connection.gateway is not None:
                gateway = OnDemandGateway(ibkr.tws, GatewayService(settings, connection, ibkr.tws))
            app = create_app(ibkr, gateway)
        self.app = app
        self.flex = (
            FlexClient(connection.flex, app.state.settings.exposure) if connection.flex else None
        )

        @app.exception_handler(ConnectorError)
        async def startup_error(request, error):
            return JSONResponse(
                status_code=503, content={"detail": str(error), "error_code": error.code}
            )

    async def call(self, request: CallRequest):
        if request.public:
            raise ValueError("--public applies to Binance calls")
        url, params = target(request, {"http://ibkr"}, "http://ibkr")
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app),
                base_url="http://ibkr",
                trust_env=False,
                follow_redirects=False,
            ) as client,
            client.stream(
                request.method,
                url,
                params=params,
                content=request.body,
                headers={"Content-Type": "application/json"} if request.body is not None else {},
            ) as response,
        ):
            return await response_result(response)

    async def sync(self, since: str | None):
        if self.flex is None:
            return await self.sync_gateway()
        snapshots, failures = [], []
        report = None
        try:
            report = await self.flex.fetch()
            snapshots.append(
                Snapshot(
                    records=report.records,
                    resources=["cash-transactions"],
                    complete=False,
                    coverage=report.coverage,
                )
            )
        except ConnectorError as error:
            failures.append(error)
        try:
            snapshots.append(await self.sync_gateway())
        except ConnectorError as error:
            failures.append(error)
        if not snapshots:
            raise failures[0]
        return Snapshot(
            records=[row for snapshot in snapshots for row in snapshot.records],
            resources=[name for snapshot in snapshots for name in snapshot.resources],
            complete=False,
            coverage=" | ".join(snapshot.coverage for snapshot in snapshots),
            account_identity=report.account_identity if report else None,
            warnings=[str(error) for error in failures],
        )

    async def sync_gateway(self):
        records = []
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://ibkr"
        ) as client:
            for resource, route in (
                ("accounts", "accounts"),
                ("balances", "account-summary"),
                ("positions", "positions"),
            ):
                response = await client.get(f"/v1/{route}")
                if response.status_code != 200:
                    body = response.json()
                    if body.get("error_code") in {"gateway_failed", "login_required"}:
                        error = (
                            LoginRequired
                            if body["error_code"] == "login_required"
                            else GatewayFailed
                        )
                        raise error(body["detail"])
                    raise ConnectorError(
                        "IBKR read failed. Check Gateway connectivity and the IBKR exposure policy."
                    )
                for item in response.json():
                    ident = item["account"]
                    if resource == "balances":
                        ident += f":{item['tag']}:{item['currency']}"
                    elif resource == "positions":
                        ident += f":{item['contract']['con_id']}"
                    records.append(
                        Record(
                            id=ident,
                            resource=resource,
                            data={
                                "provider": "ibkr",
                                **item,
                            },
                        )
                    )
        return Snapshot(
            records=records,
            resources=["accounts", "balances", "positions"],
            complete=True,
            coverage="current values allowed by the IBKR exposure policy",
        )

    async def sync_cash(self, since, until):
        report = await self.flex.fetch(datetime.fromisoformat(since), datetime.fromisoformat(until))
        return Snapshot(
            records=report.records,
            resources=["cash-transactions"],
            complete=False,
            coverage=report.coverage,
            account_identity=report.account_identity,
        )
