from __future__ import annotations

import argparse
import asyncio
import json
import logging
import socket
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from flex_fixture import TOKEN, FlexApi, cash, error, report

from folio.config import Connection, FlexSettings, Settings
from folio.flex import FlexClient, parse_report, xml
from folio.ibkr import IbkrConnector
from folio.models import ConnectorError, LoginRequired, SchemaChanged
from folio.service import create_app
from folio.store import Store
from ibkr_tws_http.app import create_app as ibkr_app
from ibkr_tws_http.config import ExposureConfig, ServerConfig
from ibkr_tws_http.config import Settings as IbkrSettings
from ibkr_tws_http.mock_tws import create_mock_gateway


def service(tmp_path, *, api=None, exposure=None):
    api = api or FlexApi()
    settings = IbkrSettings(server=ServerConfig(), exposure=exposure or ExposureConfig())
    connection = Connection("ibkr", "ibkr", min_sync_seconds=1, flex=FlexSettings("12345"))
    connector = IbkrConnector(connection, app=ibkr_app(settings, create_mock_gateway(settings.tws)))
    (tmp_path / ".env.local").write_text(f"IBKR_FLEX_TOKEN={TOKEN}\n")
    connector.flex = FlexClient(
        connection.flex, settings.exposure, transport=httpx.MockTransport(api.handle), pace=0
    )
    app = create_app(Settings(tmp_path / "state", (connection,)), connectors={"ibkr": connector})
    return app, connector, api


def test_live_reports_preserve_money_filter_funding_and_never_start_gateway(tmp_path, capsys):
    app, connector, api = service(tmp_path, api=FlexApi(pending=2))

    async def forbidden(*args, **kwargs):
        raise AssertionError("cash history must not call Gateway")

    connector.call = forbidden
    with TestClient(app) as client:
        caps = client.get("/v1/connections").json()[0]
        assert "cash-transactions" in caps["resources"]
        response = client.get(
            "/v1/connections/ibkr/live/cash-transactions",
            params={"since": "2026-11-01", "until": "2026-12-01", "direction": "deposit"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] and not body["scope"]["history_complete"]
        assert len(body["items"]) == 1
        assert body["items"][0]["amount"] == {
            "amount": "1000.1234567890123456789",
            "currency": "USD",
        }
        assert body["items"][0]["occurred_at"] == "2026-11-01T00:00:00"
        assert body["scope"]["statements"][0]["to_date"] == "2026-11-30"
        assert "U123" not in response.text
        assert TOKEN not in response.text
        assert len(api.requests) == 4
        params = api.requests[0].url.params
        assert params["fd"] == "20261101" and params["td"] == "20261130"
        assert (
            client.get("/v1/connections/ibkr/records/cash-transactions").json()["snapshot"] is None
        )
    assert TOKEN not in capsys.readouterr().err


@pytest.mark.parametrize(
    "params",
    [
        {"since": "2026-11-01"},
        {"until": "2026-12-01"},
        {"since": "2025-01-01", "until": "2026-12-01"},
        {"since": "2026-11-01T12:00:00Z", "until": "2026-12-01"},
        {"symbol": "AAPL"},
        {"market": "spot"},
        {"currency": "USD"},
        {"limit": 1},
        {"cursor": "abc"},
        {"direction": "all"},
    ],
)
def test_unsupported_filters_fail_before_credentials_or_network(tmp_path, params):
    app, _, api = service(tmp_path)
    (tmp_path / ".env.local").unlink()
    with TestClient(app) as client:
        response = client.get("/v1/connections/ibkr/live/cash-transactions", params=params)
        assert response.status_code in {400, 422}, response.text
        assert api.requests == []


@pytest.mark.parametrize(
    "code,message",
    [
        (1012, "expired"),
        (1015, "invalid"),
        (1013, "IP restriction"),
        (1014, "query ID"),
        (1018, "rate limit"),
    ],
)
def test_provider_errors_are_safe_even_with_http_200(tmp_path, code, message, capsys):
    app, _, _ = service(tmp_path, api=FlexApi(error(code)))
    with TestClient(app) as client:
        response = client.get("/v1/connections/ibkr/live/cash-transactions")
        assert response.status_code == 502
        assert message in response.json()["error"]
        assert TOKEN not in response.text and "private broker error" not in response.text
    assert TOKEN not in capsys.readouterr().err


@pytest.mark.parametrize(
    "body",
    [
        b"<!DOCTYPE x [<!ENTITY boom 'secret'>]><x>&boom;</x>",
        b"not xml",
        b"<broken>",
        b"<FlexQueryResponse><FlexStatements/></FlexQueryResponse>",
        report(section=False),
        report([cash(transactionID="")]),
        report([cash(amount="NaN")]),
        report([cash(levelOfDetail="SUMMARY")]),
        report([cash(accountId="U999")]),
        report([cash(), cash(amount="2")]),
    ],
)
def test_bad_or_incomplete_reports_never_become_empty_successes(body):
    with pytest.raises(SchemaChanged):
        parse_report(xml(body), ExposureConfig())


def test_empty_detail_section_and_summary_rows_and_account_policy():
    assert parse_report(xml(report([])), ExposureConfig()).records == []
    data = parse_report(
        xml(report([cash(), cash(levelOfDetail="SUMMARY")])),
        ExposureConfig(account_aliases={"U123": "brokerage"}),
    )
    assert len(data.records) == 1
    assert data.records[0].data["account"] == "brokerage"
    assert "U123" not in data.records[0].model_dump_json()
    with pytest.raises(ConnectorError, match="No Flex report accounts"):
        parse_report(xml(report()), ExposureConfig(allowed_accounts=frozenset({"U999"})))


def test_multiaccount_reports_keep_source_ids_distinct_and_enforce_account_allowlist():
    root = xml(report([cash()]))
    statements = root.find("FlexStatements")
    statements.append(
        xml(report([cash(accountId="U999")], account="U999")).find("FlexStatements/FlexStatement")
    )
    statements.set("count", "2")
    parsed = parse_report(root, ExposureConfig())
    assert len({row.id for row in parsed.records}) == 2
    assert len({row.data["account_key"] for row in parsed.records}) == 2
    assert {row.data["account"] for row in parsed.records} == {"account"}
    filtered = parse_report(root, ExposureConfig(allowed_accounts=frozenset({"U123"})))
    assert len(filtered.records) == 1 and len(filtered.statements) == 1
    statements.set("count", "3")
    with pytest.raises(SchemaChanged, match="statement count"):
        parse_report(root, ExposureConfig())


def finish_job(client, body):
    response = client.post("/v1/connections/ibkr/sync", json=body)
    assert response.status_code == 202, response.text
    ident = response.json()["id"]
    for _ in range(100):
        job = client.get(f"/v1/jobs/{ident}").json()
        if job["state"] not in {"queued", "running"}:
            return job
        time.sleep(0.03)
    raise AssertionError("job did not finish")


def test_backfill_and_repeat_sync_archive_without_gateway_and_filter_before_pagination(tmp_path):
    app, connector, api = service(tmp_path)

    async def logged_out():
        raise LoginRequired("IBKR is not authenticated yet")

    connector.sync_gateway = logged_out
    with TestClient(app) as client:
        bounds = {"since": "2026-11-01", "until": "2026-12-01"}
        job = finish_job(client, bounds)
        assert job["state"] == "completed" and job["warnings"] == []
        assert job["records"] == 3 and not job["complete"]
        assert len(api.requests) == 2
        job = finish_job(client, {})
        assert job["state"] == "completed" and job["warnings"] == ["IBKR is not authenticated yet"]
        assert api.requests[-2].url.params["p"] == "365"
        result = client.get(
            "/v1/connections/ibkr/records/cash-transactions",
            params={"direction": "withdrawal", "limit": 1},
        ).json()
        assert result["items"][0]["amount"]["amount"] == "-20.50"
        assert result["next_offset"] is None
        assert (
            len(client.get("/v1/connections/ibkr/records/cash-transactions").json()["items"]) == 3
        )
        assert client.get(
            "/v1/connections/ibkr/records/cash-transactions", params={"since": "2026-11-01"}
        ).json()["items"]
        assert (
            client.get(
                "/v1/connections/ibkr/records/cash-transactions", params={"since": "2026-11-02"}
            ).json()["items"]
            == []
        )
        api.body = error(1015)
        assert finish_job(client, bounds)["state"] == "failed"
        assert (
            len(client.get("/v1/connections/ibkr/records/cash-transactions").json()["items"]) == 3
        )
    reopened = Store(tmp_path / "state")
    assert len(reopened.read("ibkr", "cash-transactions", None, 100, 0)["items"]) == 3


def test_account_change_replaces_old_history_and_policy_change_invalidates_cache(tmp_path):
    app, _, api = service(tmp_path)
    with TestClient(app) as client:
        bounds = {"since": "2026-11-01", "until": "2026-12-01"}
        assert finish_job(client, bounds)["records"] == 3
        api.body = report([cash("9", accountId="U999")], account="U999")
        assert finish_job(client, bounds)["records"] == 1
        assert (
            len(client.get("/v1/connections/ibkr/records/cash-transactions").json()["items"]) == 1
        )
    path = tmp_path / "ibkr.toml"
    path.write_text("")
    connection = Connection("ibkr", "ibkr", ibkr_config=path, flex=FlexSettings("12345"))
    app.state.store.register(connection)
    with app.state.store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 0


def test_protocol_redirects_limits_and_network_errors_do_not_leak_tokens(tmp_path, monkeypatch):
    (tmp_path / ".env.local").write_text(f"IBKR_FLEX_TOKEN={TOKEN}\n")

    async def fetch(handler):
        client = FlexClient(
            FlexSettings("12345"), ExposureConfig(), transport=httpx.MockTransport(handler), pace=0
        )
        return await client.fetch()

    for response in [
        httpx.Response(302, headers={"Location": "https://evil.test"}),
        httpx.Response(500, text=TOKEN),
        httpx.Response(429),
    ]:
        with pytest.raises(ConnectorError) as raised:
            asyncio.run(fetch(lambda request, result=response: result))
        assert TOKEN not in str(raised.value)

    def fail(request):
        raise httpx.ReadTimeout(str(request.url), request=request)

    with pytest.raises(ConnectorError) as raised:
        asyncio.run(fetch(fail))
    assert TOKEN not in str(raised.value)
    monkeypatch.setattr("folio.flex.MAX_BODY", 32)
    with pytest.raises(ConnectorError, match="shorter period"):
        asyncio.run(fetch(lambda request: httpx.Response(200, content=b"x" * 33)))


def test_missing_token_and_bounded_pending_reports(tmp_path):
    client = FlexClient(FlexSettings("12345"), ExposureConfig(), pace=0)
    with pytest.raises(LoginRequired, match="folio credentials ibkr-flex"):
        asyncio.run(client.fetch())
    (tmp_path / ".env.local").write_text(f"IBKR_FLEX_TOKEN={TOKEN}\n")
    api = FlexApi(pending=99)
    client.transport = httpx.MockTransport(api.handle)
    with pytest.raises(ConnectorError, match="still generating"):
        asyncio.run(client.fetch())
    assert len(api.requests) == 11


def test_config_validation_and_setup(tmp_path, monkeypatch):
    from test_folio_configure import cli

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    path = tmp_path / "folio.toml"
    legacy = tmp_path / "ibkr.toml"
    legacy.write_text("")
    args = (
        "setup",
        "ibkr",
        "--yes",
        "--configure-only",
        "--ibkr-config",
        str(legacy),
        "--flex-query-id",
        "12345",
        "--flex-history-days",
        "90",
    )
    cli(path, *args)
    settings = Settings.load(path)
    assert settings.connection("ibkr").flex == FlexSettings("12345", 90)
    original = path.read_text()
    cli(path, *args)
    assert path.read_text() == original
    assert "token" not in original
    for invalid in (
        {"query_id": 123},
        {"query_id": "no"},
        {"query_id": "1", "token": TOKEN},
        {"query_id": "1", "history_days": 366},
    ):
        with pytest.raises(ValueError):
            FlexSettings.load(invalid)
    with pytest.raises(ValueError, match="IBKR provider"):
        Settings.from_data(
            {"connections": {"wolt": {"provider": "wolt", "flex": {"query_id": "1"}}}}, path
        )
    assert "cash-transactions" not in replace(settings.connection("ibkr"), flex=None).resources


def test_concurrent_different_backfills_are_not_silently_reused(tmp_path):
    store = Store(tmp_path)
    store.register(Connection("ibkr", "ibkr"))
    first = store.queue("ibkr", "2025-01-01", "2025-12-31")
    assert first == store.queue("ibkr", "2025-01-01", "2025-12-31")
    with pytest.raises(ValueError, match="different date range"):
        store.queue("ibkr", "2026-01-01", "2026-12-31")


def test_flex_credentials_are_private_and_never_sent_to_gateway(tmp_path, monkeypatch, capsys):
    from folio import configure
    from folio.credentials import read_credentials

    path = tmp_path / ".env.local"
    path.write_text("IBKR_USERNAME=fixture\nIBKR_PASSWORD=password\n")
    monkeypatch.setattr(configure.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(configure.getpass, "getpass", lambda _: TOKEN)
    configure.credentials(argparse.Namespace(provider="ibkr-flex", env_file=path))
    assert read_credentials("ibkr-flex", path) == {"token": TOKEN}
    assert read_credentials("ibkr", path) == {"username": "fixture", "password": "password"}
    assert path.stat().st_mode & 0o777 == 0o600
    assert TOKEN not in capsys.readouterr().out


def test_verbose_httpx_logging_cannot_expose_flex_token(tmp_path, caplog):
    app, _, _ = service(tmp_path)
    with caplog.at_level(logging.DEBUG, logger="httpx"), TestClient(app) as client:
        assert client.get("/v1/connections/ibkr/live/cash-transactions").json()["ok"]
    assert TOKEN not in caplog.text
    assert "HTTP Request" in caplog.text


def test_actual_daemon_cli_live_read_backfill_and_cached_deposits(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    path = tmp_path / "folio.toml"
    ibkr = tmp_path / "ibkr.toml"
    ibkr.write_text("")
    path.write_text(
        f"[server]\nport={port}\n[storage]\npath={json.dumps(str(tmp_path / 'state'))}\n"
        f"[connections.ibkr]\nprovider='ibkr'\nibkr_config={json.dumps(str(ibkr))}\n"
        "[connections.ibkr.flex]\nquery_id='12345'\n"
    )
    (tmp_path / ".env.local").write_text(f"IBKR_FLEX_TOKEN={TOKEN}\n")
    command = [str(Path(sys.executable).parent / "folio"), "--config", str(path)]
    with (tmp_path / "daemon.log").open("w") as log:
        daemon = subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).with_name("folio_ibkr_fixture.py")),
                "--config",
                str(path),
            ],
            stdout=log,
            stderr=log,
        )
        try:
            with httpx.Client(trust_env=False) as client:
                for _ in range(100):
                    try:
                        if client.get(f"http://127.0.0.1:{port}/healthz").is_success:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.05)
                else:
                    raise AssertionError("fixture daemon did not start")

            def run(*args):
                result = subprocess.run(
                    [*command, *args], capture_output=True, text=True, timeout=20
                )
                assert result.returncode == 0, result.stderr
                assert TOKEN not in result.stdout + result.stderr
                return json.loads(result.stdout)

            live = run("read", "ibkr", "cash-transactions", "--live", "--direction", "deposit")
            assert len(live["items"]) == 1 and live["scope"]["source"] == "flex"
            job = run("sync", "ibkr", "--since", "2026-11-01", "--until", "2026-12-01")
            assert job["state"] == "completed" and job["records"] == 3
            cached = run("read", "ibkr", "cash-transactions", "--direction", "deposit")
            assert len(cached["items"]) == 1
            assert cached["items"][0]["amount"]["amount"] == "1000.1234567890123456789"
            assert cached["snapshot"]["coverage"].startswith("IBKR Flex report coverage")
        finally:
            daemon.terminate()
            daemon.wait(timeout=15)
    assert TOKEN not in (tmp_path / "daemon.log").read_text()
