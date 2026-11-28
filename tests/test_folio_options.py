from __future__ import annotations

import json
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from folio.calls import CallResult
from folio.config import Connection, Settings
from folio.ibkr import IbkrConnector
from folio.service import create_app
from ibkr_tws_http.app import create_app as ibkr_app
from ibkr_tws_http.config import ServerConfig, TwsConfig
from ibkr_tws_http.config import Settings as IbkrSettings
from ibkr_tws_http.mock_tws import UNDERLYING, create_mock_gateway


def service(tmp_path, *, exposure=None):
    old = IbkrSettings(server=ServerConfig(), tws=TwsConfig(request_timeout_seconds=0.25))
    if exposure:
        old = replace(old, exposure=replace(old.exposure, **exposure))
    connection = Connection("broker", "ibkr")
    connector = IbkrConnector(connection, app=ibkr_app(old, create_mock_gateway(old.tws)))
    return create_app(Settings(tmp_path, (connection,)), connectors={"broker": connector})


def test_options_use_existing_ibkr_policy_and_delayed_model_workflow(tmp_path):
    app = service(tmp_path)
    with TestClient(app) as client:
        caps = client.get("/v1/connections").json()[0]
        assert {"options", "option-chains"} <= set(caps["live_resources"])
        assert not {"options", "option-chains"} & set(caps["resources"])
        assert client.get("/v1/connections/broker/records/options").status_code == 404
        definitions = client.get(
            "/v1/connections/broker/live/option-chains", params={"symbol": "XXI"}
        ).json()
        assert definitions["ok"] and definitions["next_cursor"] is None
        assert definitions["items"][0]["expirations"] == ["20280121"]
        assert definitions["items"][0]["strikes"] == ["2.5", "5.0", "7.5", "10.0"]
        assert definitions["scope"]["underlying"]["con_id"] == UNDERLYING.conId
        portfolio = client.get(
            "/v1/connections/broker/live/options", params={"timeout_seconds": 3}
        ).json()
        assert portfolio["ok"] and portfolio["scope"]["selection"] == "portfolio"
        assert portfolio["summary"]["coverage_percentage"] == "100.0"
        assert portfolio["summary"]["position_count"] == 2
        assert {row["position"] for row in portfolio["items"]} == {"3", "-2"}
        assert {row["account"] for row in portfolio["items"]} == {"account"}
        assert "DU424242" not in json.dumps(portfolio)
        for row in portfolio["items"]:
            snapshot = row["snapshot"]
            assert snapshot["market_data_type"] in {"delayed", "delayed-frozen"}
            assert snapshot["model_complete"] and not snapshot["market_quote_complete"]
            assert snapshot["implied_volatility"]["source"] == "model"
            assert (
                snapshot["implied_volatility"]["market_mid_rejection_reason"]
                == "missing_bid_or_ask"
            )
            assert float(snapshot["implied_volatility"]["value"]) > 0
            assert snapshot["option_computations"]["model"]["delta"] is not None
        chain = client.get(
            "/v1/connections/broker/live/options",
            params={
                "symbol": "XXI",
                "expiration": "20280121",
                "strike_min": 2.5,
                "strike_max": 5,
                "market_data_type": "delayed",
                "timeout_seconds": 3,
            },
        ).json()
        assert chain["ok"] and chain["scope"]["selection"] == "chain"
        assert len(chain["items"]) == 4
        assert {row["contract"]["right"] for row in chain["items"]} == {"C", "P"}
        assert chain["summary"]["requested_market_data_type"] == "delayed"
        assert chain["summary"]["underlying_error"] is not None
        assert not chain["summary"]["complete"]
        assert chain["summary"]["collection_started_at"]
        assert chain["next_cursor"] is None and chain["page_full"] is None
        endpoints = [row["fields"].get("endpoint", "") for row in chain["logs"]]
        assert any(url.endswith("/v1/options/chain-snapshot") for url in endpoints)
        with app.state.store.db() as db:
            for table in ("jobs", "records", "snapshots"):
                assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


@pytest.mark.parametrize(
    "resource,params",
    [
        ("options", {"symbol": "XXI", "expiration": "20280121", "timeout_seconds": 1}),
        ("options", {"timeout_seconds": 1}),
    ],
)
def test_option_reads_preserve_exposure_denial(tmp_path, resource, params):
    with TestClient(service(tmp_path, exposure={"features": frozenset({"positions"})})) as client:
        response = client.get(f"/v1/connections/broker/live/{resource}", params=params)
        result = response.json()
        assert not result["ok"] and result["status"] == 403
        assert result["items"] == [] and result["error"]["detail"]


def test_empty_held_options_respect_account_exposure(tmp_path):
    with TestClient(
        service(tmp_path, exposure={"allowed_accounts": frozenset({"DU000000"})})
    ) as client:
        result = client.get("/v1/connections/broker/live/options").json()
        assert result["ok"] and result["items"] == []
        assert result["summary"]["position_count"] == 0


def test_volatility_history_returns_both_labeled_series_through_normal_live_read(tmp_path):
    app = service(tmp_path)
    with TestClient(app) as client:
        caps = client.get("/v1/connections").json()[0]
        assert "volatility-history" in caps["live_resources"]
        assert "volatility-history" not in caps["resources"]
        assert client.get("/v1/connections/broker/records/volatility-history").status_code == 404
        result = client.get(
            "/v1/connections/broker/live/volatility-history",
            params={"symbol": "XXI", "duration": "6 M", "until": "2026-08-26T04:00:00+04:00"},
        ).json()
        assert result["ok"] and result["resource"] == "volatility-history"
        implied, realized = result["items"]
        assert implied["data_type"] == "OPTION_IMPLIED_VOLATILITY"
        assert implied["name"] == "ib_30_day_at_market_implied_volatility"
        assert realized["data_type"] == "HISTORICAL_VOLATILITY"
        assert realized["name"] == "ib_30_day_historical_volatility"
        for series in result["items"]:
            assert series["window_calendar_days"] == 30 and series["units"] == "decimal"
            assert len(series["bars"]) == 5 and series["bars"][0]["time"] == "20260801"
        assert implied["bars"][-1]["close"] == "0.69"
        assert realized["bars"][-1]["close"] == "0.5"
        assert result["summary"]["duration"] == "6 M"
        assert result["summary"]["end"] == "2026-08-26T00:00:00Z"
        assert result["summary"]["bar_size"] == "1 day"
        assert result["summary"]["regular_trading_hours_only"]
        assert result["next_cursor"] is None and result["page_full"] is None
        assert any(
            row["fields"].get("endpoint", "").endswith("/v1/volatility/history")
            for row in result["logs"]
        )
        with app.state.store.db() as db:
            for table in ("jobs", "records", "snapshots"):
                assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


@pytest.mark.parametrize(
    "exposure",
    [{"features": frozenset({"positions"})}, {"allowed_symbols": frozenset({"AAPL"})}],
)
def test_volatility_history_preserves_exposure_denials(tmp_path, exposure):
    with TestClient(service(tmp_path, exposure=exposure)) as client:
        result = client.get(
            "/v1/connections/broker/live/volatility-history", params={"symbol": "XXI"}
        ).json()
        assert not result["ok"] and result["status"] == 403
        assert result["items"] == [] and result["error"]["detail"]


class Replies:
    def __init__(self, replies=()):
        self.replies = iter(replies)
        self.calls = []

    async def call(self, request):
        self.calls.append(request)
        return next(self.replies)


@pytest.mark.parametrize(
    "provider,resource,params",
    [
        ("ibkr", "options", {"symbol": "XXI"}),
        ("ibkr", "options", {"expiration": "20280121"}),
        ("ibkr", "options", {"strike_min": 1}),
        ("ibkr", "options", {"exchange": "SMART"}),
        ("ibkr", "options", {"symbol": "XXI", "expiration": "20280230"}),
        (
            "ibkr",
            "options",
            {"symbol": "XXI", "expiration": "20280121", "strike_min": 5, "strike_max": 2},
        ),
        ("ibkr", "options", {"symbol": "XXI", "expiration": "20280121", "max_contracts": 41}),
        ("ibkr", "options", {"timeout_seconds": 121}),
        ("ibkr", "options", {"strike_min": "nan"}),
        ("ibkr", "options", {"market_data_type": "unknown"}),
        ("ibkr", "options", {"since": "2026-01-01"}),
        ("ibkr", "options", {"market": "usdm"}),
        ("ibkr", "options", {"limit": 1}),
        ("ibkr", "options", {"endpoint": "/v1/positions"}),
        ("ibkr", "option-chains", {}),
        ("ibkr", "option-chains", {"symbol": "XXI", "market_data_type": "auto"}),
        ("ibkr", "positions", {"market_data_type": "auto"}),
        ("binance", "positions", {"market": "usdm", "market_data_type": "auto"}),
        ("binance", "positions", {"market": "usdm", "symbol": "BRK B"}),
        ("wolt", "orders", {"expiration": "20280121"}),
        ("ibkr", "volatility-history", {}),
        ("ibkr", "volatility-history", {"symbol": "XXI", "duration": "0 M"}),
        ("ibkr", "volatility-history", {"symbol": "XXI", "duration": "-6 M"}),
        ("ibkr", "volatility-history", {"symbol": "XXI", "duration": "1 S"}),
        ("ibkr", "volatility-history", {"symbol": "XXI", "since": "2026-08-01"}),
        ("ibkr", "volatility-history", {"symbol": "XXI", "cursor": "next"}),
        ("ibkr", "volatility-history", {"symbol": "XXI", "expiration": "20280121"}),
        ("ibkr", "volatility-history", {"symbol": "XXI", "market_data_type": "delayed"}),
        ("ibkr", "volatility-history", {"symbol": "XXI", "market": "usdm"}),
        ("ibkr", "volatility-history", {"symbol": "XXI", "limit": 5}),
        ("ibkr", "options", {"duration": "6 M"}),
        ("ibkr", "positions", {"duration": "6 M"}),
        ("binance", "positions", {"market": "usdm", "duration": "6 M"}),
        ("wolt", "orders", {"duration": "6 M"}),
    ],
)
def test_options_reject_inapplicable_or_unbounded_filters_before_provider_calls(
    tmp_path, provider, resource, params
):
    connector = Replies()
    app = create_app(
        Settings(tmp_path, (Connection("test", provider),)), connectors={"test": connector}
    )
    with TestClient(app) as client:
        response = client.get(f"/v1/connections/test/live/{resource}", params=params)
        assert response.status_code in {400, 422}, response.text
        assert connector.calls == []


def test_volatility_history_uses_contract_filters_and_preserves_broker_errors(tmp_path):
    error = {"detail": "No historical data subscription", "code": 162}
    connector = Replies([CallResult(502, json.dumps(error))])
    app = create_app(
        Settings(tmp_path, (Connection("test", "ibkr"),)), connectors={"test": connector}
    )
    with TestClient(app) as client:
        result = client.get(
            "/v1/connections/test/live/volatility-history",
            params={"symbol": "XXI", "underlying_con_id": 123, "exchange": "NASDAQ"},
        ).json()
    assert not result["ok"] and result["status"] == 502
    assert result["error"] == error and result["items"] == []
    (request,) = connector.calls
    assert request.endpoint == "/v1/volatility/history" and request.method == "POST"
    body = json.loads(request.body)
    assert body["contract"]["con_id"] == 123 and body["contract"]["exchange"] == "NASDAQ"
    assert body["contract"]["currency"] == "USD" and body["contract"]["sec_type"] == "STK"
    assert body["duration"] == "1 M" and body["end"] is None


def test_partial_quotes_and_batch_metadata_are_not_discarded(tmp_path):
    body = {
        "quotes": [{"snapshot": None, "error": {"code": 354, "message": "No data"}, "attempts": 2}],
        "coverage_percentage": 0,
        "returned_count": 0,
        "position_count": 1,
        "requested_market_data_type": "delayed",
        "retried_contracts": 1,
        "collected_at": "2026-11-27T18:00:00Z",
    }
    connector = Replies([CallResult(200, json.dumps(body))])
    app = create_app(
        Settings(tmp_path, (Connection("test", "ibkr"),)), connectors={"test": connector}
    )
    with TestClient(app) as client:
        result = client.get("/v1/connections/test/live/options").json()
        assert result["ok"] and result["items"] == body["quotes"]
        assert result["summary"] == {key: value for key, value in body.items() if key != "quotes"}


def test_chain_discovery_requires_an_unambiguous_exposed_underlying(tmp_path):
    def contract(ident):
        return {
            "contract": {"symbol": "BRK B", "con_id": ident, "sec_type": "STK", "currency": "USD"},
            "derivative_security_types": ["OPT"],
        }

    search = CallResult(200, json.dumps([contract(1), contract(2)]))
    connector = Replies([search, search, CallResult(200, "[]")])
    app = create_app(
        Settings(tmp_path, (Connection("test", "ibkr"),)), connectors={"test": connector}
    )
    with TestClient(app) as client:
        response = client.get("/v1/connections/test/live/option-chains", params={"symbol": "BRK B"})
        assert response.status_code == 400 and "ambiguous" in response.text
        assert len(connector.calls) == 1
        result = client.get(
            "/v1/connections/test/live/option-chains",
            params={"symbol": "BRK B", "underlying_con_id": 2},
        ).json()
        assert result["ok"]
        assert dict(connector.calls[-1].params)["underlying_con_id"] == "2"
