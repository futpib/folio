from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from binance_fixture import KEY, NOW, SECRET, Api, income, trade

from folio.binance import BinanceConnector, Credentials, income_record
from folio.config import BinanceSettings, Connection
from folio.history import DAY, Archive, gaps, interest_record
from folio.history_import import import_file
from folio.models import ConnectorError
from folio.store import Store


class HistoryApi(Api):
    def __init__(self):
        super().__init__()
        self.account_type = "PM_2"
        self.incomes = [income()]
        self.trades = [trade("BTCUSDT")]
        self.interest = [
            {
                "txId": 51,
                "asset": "USDT",
                "interest": "0.125",
                "interestAccuredTime": NOW - 200,
                "type": "PERIODIC",
            }
        ]
        self.fail_page = None
        self.failure = self.history_response

    def history_response(self, request):
        path = request.url.path
        params = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        if self.fail_page and self.fail_page(path, params):
            return httpx.Response(503, json={"code": -1000})
        if path.endswith("/income"):
            source = self.incomes
        elif path.endswith("/userTrades"):
            source = [r for r in self.trades if r["symbol"] == params["symbol"]]
        elif path.endswith("/marginInterestHistory"):
            source = self.interest
        elif path.endswith("/interest-history"):
            source = []
        else:
            return None
        low, high = int(params["startTime"]), int(params["endTime"])
        source = [r for r in source if low <= r.get("time", r.get("interestAccuredTime")) <= high]
        source = sorted(source, key=lambda r: r.get("time", r.get("interestAccuredTime")))
        limit = int(params.get("limit", params.get("size")))
        page = int(params.get("page", params.get("current", 1)))
        selected = source[(page - 1) * limit : page * limit]
        return httpx.Response(
            200,
            json={"rows": selected, "total": len(source)}
            if path.endswith("/marginInterestHistory")
            else selected,
        )


def worker(tmp_path, api, *, pages=100, store=None, settings=None):
    settings = settings or BinanceSettings(
        markets=("usdm",), history_days=1, sync_interval_seconds=0
    )
    config = Connection("binance", "binance", binance=settings, max_pages=pages)
    store = store or Store(tmp_path)
    store.register(config)
    connector = BinanceConnector(
        config, transport=httpx.MockTransport(api.handle), pace=0, archive=Archive(store, config.id)
    )
    connector.credentials = Credentials(KEY, SECRET)
    return connector, store


def sync(connector, store):
    job = store.queue("binance", None)
    result = asyncio.run(connector.sync(None))
    store.finish(job, result, 0)
    return result


def test_discovers_closed_symbols_and_collects_actual_cashflows(tmp_path):
    api = HistoryApi()
    api.incomes.append({**income(2), "symbol": "CLOSEDUSDT", "tradeId": "37", "info": "funding"})
    api.trades.append(trade("CLOSEDUSDT", 37))
    connector, store = worker(tmp_path, api)
    assert sync(connector, store).complete
    trades = store.read("binance", "trades", None, 100, 0)
    assert {r["symbol"] for r in trades["items"]} == {"BTCUSDT", "CLOSEDUSDT"}
    assert trades["history"]["lifetime_complete"] is False
    assert all(s["complete"] for s in trades["history"]["streams"])
    funding = store.read("binance", "income", None, 100, 0)["items"][1]
    assert funding["amount"] == "-0.0000123456789"
    assert funding["trade_id"] == "37" and funding["source"]["info"] == "funding"
    assert store.read("binance", "interest", None, 100, 0)["items"][0]["amount"] == "0.125"
    # A second sync at the same server time does not refetch completed history.
    api.requests.clear()
    sync(connector, store)
    assert not any(path.endswith(("/income", "/userTrades")) for path, _ in api.requests)


def test_failed_page_survives_restart_and_resumes_without_duplicates(tmp_path, monkeypatch):
    monkeypatch.setattr("folio.binance.PAGE_SIZE", 2)
    api = HistoryApi()
    api.incomes = [income(i) for i in range(1, 4)]
    api.fail_page = lambda path, p: path.endswith("/income") and p.get("page") == "2"
    connector, store = worker(tmp_path, api)
    with pytest.raises(ConnectorError):
        asyncio.run(connector.sync(None))
    assert len(store.read("binance", "income", None, 100, 0)["items"]) == 2
    before = Archive(store, "binance").status()
    assert any(s["pending_windows"] for s in before["streams"])
    api.fail_page = None
    api.requests.clear()
    connector, store = worker(tmp_path, api, store=Store(tmp_path))
    sync(connector, store)
    assert len(store.read("binance", "income", None, 100, 0)["items"]) == 3
    assert [p["page"] for path, p in api.requests if path.endswith("/income")] == ["2"]


def test_page_budget_makes_progress_across_jobs_and_keeps_closed_symbols(tmp_path):
    api = HistoryApi()
    connector, store = worker(tmp_path, api, pages=1)
    assert not sync(connector, store).complete
    for _ in range(6):
        result = sync(connector, store)
    assert result.complete
    api.incomes.clear()
    api.trades.clear()
    connector.options = replace(connector.options, history_days=2)
    sync(connector, store)
    assert any(p.get("symbol") == "BTCUSDT" for _, p in api.requests)
    assert store.read("binance", "trades", None, 100, 0)["items"]


def test_archive_survives_market_removal_account_switch_and_key_rotation(tmp_path):
    api = HistoryApi()
    connector, store = worker(tmp_path, api)
    sync(connector, store)
    original = store.read("binance", "income", None, 100, 0)["items"]
    archive = Archive(store, "binance")
    archive.bind("42", "rotated-key")
    assert store.read("binance", "income", None, 100, 0)["items"] == original
    archive.bind(None, "rotated-key")
    assert archive.identity == "binance:42"
    archive.bind(None, "unverified-other-key")
    assert store.read("binance", "income", None, 100, 0)["items"] == []
    assert store.read("binance", "income", None, 100, 0, "binance:42")["items"] == original
    archive.bind("43", "unverified-other-key")
    assert store.read("binance", "income", None, 100, 0)["items"] == []
    archive.bind("42", "rotated-key")
    settings = BinanceSettings(markets=("spot",), history_days=1, sync_interval_seconds=0)
    connector, store = worker(tmp_path, api, store=store, settings=settings)
    sync(connector, store)
    assert store.read("binance", "income", None, 100, 0)["items"] == original


def test_import_is_atomic_deduplicated_and_does_not_invent_coverage(tmp_path):
    api = HistoryApi()
    connector, store = worker(tmp_path, api)
    sync(connector, store)
    source = tmp_path / "income.json"
    source.write_text(json.dumps([income(), {**income(55), "time": NOW - 200 * DAY}]))
    result = import_file(store, "binance", source, "income", "usdm", "portfolio", "binance:42")
    assert not result["coverage_certified"]
    assert len(store.read("binance", "income", None, 100, 0)["items"]) == 2
    assert import_file(store, "binance", source, "income", "usdm", "portfolio", "binance:42")[
        "already_imported"
    ]
    source.write_text(json.dumps([income(66), {"broken": True}]))
    with pytest.raises(ValueError, match="row 2"):
        import_file(store, "binance", source, "income", "usdm", "portfolio", "binance:42")
    assert len(store.read("binance", "income", None, 100, 0)["items"]) == 2
    source = tmp_path / "income.csv"
    source.write_text(
        "Date(UTC),Symbol,Income Type,Income,Asset,Transaction ID,Trade ID\n"
        "2026-01-01 00:00:00,BTCUSDT,FUNDING FEE,-1.234567890123456789,USDT,99,\n"
    )
    import_file(store, "binance", source, "income", "usdm", "portfolio", "binance:42")
    item = store.read("binance", "income", None, 100, 0)["items"][0]
    assert item["amount"] == "-1.234567890123456789" and "source_csv" in item


def test_schedule_honors_cooldown_auth_failures_disable_and_existing_jobs(tmp_path, monkeypatch):
    _, store = worker(tmp_path, HistoryApi())
    now = 1_000.0
    monkeypatch.setattr("folio.store.time.time", lambda: now)
    store.queue_due("binance", 0)
    assert store.claim("binance") is None
    store.queue_due("binance", 60)
    store.queue_due("binance", 60)
    job = store.claim("binance")
    assert job and store.claim("binance") is None
    store.fail(job, "rate_limited", "rate limited", 120)
    now += 61
    store.queue_due("binance", 60)
    assert store.claim("binance") is None
    now += 60
    store.queue_due("binance", 60)
    job = store.claim("binance")
    store.fail(job, "login_required", "credentials needed", 0)
    now += 3600
    store.queue_due("binance", 60)
    assert store.claim("binance") is None
    store.queue("binance", None)
    assert store.claim("binance")


def test_intervals_do_not_hide_gaps_and_dense_pages_do_not_claim_complete(tmp_path, monkeypatch):
    assert list(gaps(1, 12, [(2, 4), (3, 5), (8, 10)])) == [(1, 1), (6, 7), (11, 12)]
    monkeypatch.setattr("folio.binance.PAGE_SIZE", 2)
    api = HistoryApi()
    api.trades = [trade("BTCUSDT", i) for i in range(4)]
    connector, store = worker(tmp_path, api, pages=100)
    result = sync(connector, store)
    assert not result.complete
    stream = next(
        s for s in Archive(store, "binance").status()["streams"] if s["resource"] == "trades"
    )
    assert not stream["complete"] and stream["missing"]


def test_old_cache_migrates_without_claiming_its_lookback_is_complete(tmp_path):
    from folio.models import Snapshot

    _, store = worker(tmp_path, HistoryApi())
    row = income_record("usdm", income())
    row.data["account_mode"] = "portfolio"
    store.finish(
        store.queue("binance", None),
        Snapshot(
            records=[row],
            resources=["income"],
            complete=True,
            coverage="old snapshot",
            account_identity="binance:42",
            credential_identity="old-key",
        ),
        0,
    )
    archive = Archive(store, "binance")
    archive.bind("43", "new-key")
    assert store.read("binance", "income", None, 100, 0)["items"] == []
    old = store.read("binance", "income", None, 100, 0, "binance:42")
    assert len(old["items"]) == 1
    assert old["history"]["streams"] == [] and not old["history"]["lifetime_complete"]


def test_retention_cutoff_keeps_the_readable_part_of_a_pending_window(tmp_path):
    _, store = worker(tmp_path, HistoryApi())
    archive = Archive(store, "binance")
    archive.bind("42", "key")
    stream = archive.plan("usdm", "portfolio", "income", "", 100, 1000)
    archive.expire(archive.task(stream), 500)
    task = archive.task(stream)
    assert (task["low"], task["high"]) == (500, 1000)
    archive.checkpoint(task, [])
    archive.state(stream, "complete")
    status = archive.status()["streams"][0]
    assert status["ranges"] == [(500, 1000)]
    assert status["blocked_windows"] == [(100, 499)] and not status["complete"]


def test_final_page_commits_coverage_in_the_same_transaction(tmp_path):
    _, store = worker(tmp_path, HistoryApi())
    archive = Archive(store, "binance")
    archive.bind("42", "key")
    stream = archive.plan("usdm", "portfolio", "income", "", NOW - 1000, NOW)
    archive.checkpoint(archive.task(stream), [])
    # Simulate a process dying before any separate status/snapshot update.
    restarted = Archive(Store(tmp_path), "binance")
    assert restarted.status()["streams"][0]["complete"]


def test_interest_without_provider_ids_preserves_distinct_rows_at_the_same_time(tmp_path):
    _, store = worker(tmp_path, HistoryApi())
    archive = Archive(store, "binance")
    archive.bind("42", "key")
    row = {"asset": "USDT", "interestAccuredTime": NOW, "interest": "1.25"}
    first = interest_record("negative", row)
    second = interest_record("negative", {**row, "interest": "2.50"})
    with store.db() as db:
        archive.save_records(db, [first, second, first])
    records = store.read("binance", "interest", None, 100, 0)["items"]
    assert len(records) == 2
    assert {r["identity_quality"] for r in records} == {"content_derived"}


def test_repeated_income_page_is_blocked_and_denied_stream_does_not_stop_others(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("folio.binance.PAGE_SIZE", 2)
    api = HistoryApi()
    original = api.history_response

    def response(request):
        if request.url.path.endswith("/income"):
            return httpx.Response(200, json=[income(1), income(2)])
        if request.url.path.endswith("/marginInterestHistory"):
            return httpx.Response(401, json={"code": -2015})
        return original(request)

    api.failure = response
    connector, store = worker(tmp_path, api)
    assert not sync(connector, store).complete
    assert store.read("binance", "trades", None, 100, 0)["items"]
    streams = Archive(store, "binance").status()["streams"]
    assert next(s for s in streams if s["resource"] == "income")["blocked_windows"]
    assert next(s for s in streams if s["symbol"] == "margin")["status"] == "denied"


def test_real_daemon_schedules_collection_and_cli_reads_and_imports_archive(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    config = tmp_path / "folio.toml"
    config.write_text(f"""[server]
port = {port}
[storage]
path = {json.dumps(str(tmp_path / "state"))}
[connections.binance]
provider = "binance"
min_sync_seconds = 1
[connections.binance.binance]
markets = ["usdm"]
history_days = 1
sync_interval_seconds = 60
""")
    program = """
import httpx
from test_binance_history import HistoryApi
from binance_fixture import KEY, SECRET
from folio.binance import BinanceConnector, Credentials
from folio.cli import daemon
original = BinanceConnector.__init__
api = HistoryApi()
def initialize(self, *args, **kwargs):
    original(self, *args, **kwargs, transport=httpx.MockTransport(api.handle), pace=0)
    self.credentials = Credentials(KEY, SECRET)
BinanceConnector.__init__ = initialize
daemon()
"""
    command = [str(Path(sys.executable).parent / "folio"), "--config", str(config)]
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parent)}
    with (tmp_path / "daemon.log").open("w") as log:
        daemon = subprocess.Popen(
            [sys.executable, "-c", program, "--config", str(config)],
            env=env,
            stdout=log,
            stderr=log,
        )
        try:
            with httpx.Client(trust_env=False, timeout=1) as client:
                for _ in range(100):
                    try:
                        report = client.get(
                            f"http://127.0.0.1:{port}/v1/connections/binance/history"
                        ).json()
                        if report["streams"] and all(s["complete"] for s in report["streams"]):
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.05)
                else:
                    raise AssertionError((tmp_path / "daemon.log").read_text())
            result = subprocess.run(
                [*command, "history", "binance"], check=True, capture_output=True
            )
            assert json.loads(result.stdout)["account"] == "binance:42"
            result = subprocess.run(
                [*command, "read", "binance", "income"], check=True, capture_output=True
            )
            assert len(json.loads(result.stdout)["items"]) == 1
            imported = tmp_path / "older.json"
            imported.write_text(json.dumps([income(99)]))
            result = subprocess.run(
                [
                    *command,
                    "import",
                    "binance",
                    "income",
                    str(imported),
                    "--account",
                    "binance:42",
                    "--market",
                    "usdm",
                    "--account-mode",
                    "portfolio",
                ],
                check=True,
                capture_output=True,
            )
            assert json.loads(result.stdout)["records"] == 1
            result = subprocess.run(
                [*command, "read", "binance", "income", "--account", "binance:42"],
                check=True,
                capture_output=True,
            )
            assert len(json.loads(result.stdout)["items"]) == 2
        finally:
            daemon.terminate()
            daemon.wait(timeout=10)
