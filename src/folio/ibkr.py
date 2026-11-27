from __future__ import annotations

import httpx
from fastapi.responses import JSONResponse

from ibkr_tws_http.app import create_app
from ibkr_tws_http.config import Settings as IbkrSettings

from .calls import CallRequest, response_result, target
from .config import Connection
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
