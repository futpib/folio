from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
from binance_fixture import KEY, SECRET, order


def test_actual_daemon_and_cli_follow_detach_and_cached_read(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = tmp_path / "folio.toml"
    config.write_text(f"""[server]
port = {port}
[storage]
path = {json.dumps(str(tmp_path / "state"))}
[connections.wolt]
provider = "wolt"
credential_adapter = true
""")
    executable = Path(sys.executable).parent
    command = [str(executable / "folio"), "--config", str(config)]
    with (tmp_path / "daemon.log").open("w") as log:
        daemon = subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).with_name("folio_cli_fixture.py")),
                "--config",
                str(config),
            ],
            stdout=log,
            stderr=log,
        )
        follow = None
        try:
            with httpx.Client(trust_env=False) as client:
                for _ in range(100):
                    try:
                        assert client.get(f"http://127.0.0.1:{port}/healthz").is_success
                        break
                    except httpx.TransportError:
                        time.sleep(0.1)
                else:
                    raise AssertionError("daemon did not start")
            result = subprocess.run([*command, "connections"], check=True, capture_output=True)
            assert json.loads(result.stdout)[0]["id"] == "wolt"
            result = subprocess.run(
                [*command, "sync", "wolt", "--detach"], check=True, capture_output=True
            )
            job = json.loads(result.stdout)
            assert job["state"] == "queued"
            follow = subprocess.Popen(
                [*command, "job", job["id"], "--follow"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            output, error = follow.communicate(timeout=10)
            assert follow.returncode == 0, error.decode()
            assert json.loads(output)["state"] == "completed"
            result = subprocess.run(
                [*command, "read", "wolt", "orders", "--since", "2026-10-01"],
                check=True,
                capture_output=True,
            )
            payload = json.loads(result.stdout)
            assert payload["items"][0]["merchant"] == "Test café"
            assert payload["undated_included"]
            assert payload["items"][0]["occurred_at"] is None
        finally:
            if follow is not None and follow.poll() is None:
                follow.terminate()
                follow.wait(timeout=5)
            daemon.terminate()
            daemon.wait(timeout=15)


def test_actual_cli_reads_orders_and_fails_on_incomplete_snapshot(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = tmp_path / "folio.toml"
    config.write_text(f"""[server]
port = {port}
[storage]
path = {json.dumps(str(tmp_path / "state"))}
[connections.binance]
provider = "binance"
""")
    (tmp_path / ".env.local").write_text(f"BINANCE_API_KEY={KEY}\nBINANCE_API_SECRET={SECRET}\n")
    (tmp_path / "account-mode.json").write_text('"PM_2"')
    (tmp_path / "forbid-zond").touch()
    command = [str(Path(sys.executable).parent / "folio"), "--config", str(config)]
    read = [
        *command,
        "read",
        "binance",
        "orders",
        "--live",
        "--market",
        "usdm",
        "--account-mode",
        "portfolio",
        "--verbose",
    ]
    with (tmp_path / "daemon.log").open("w") as log:
        daemon = subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).with_name("binance_zond_fixture.py")),
                "--daemon",
                "--config",
                str(config),
            ],
            stdout=log,
            stderr=log,
            cwd=tmp_path,
        )
        try:
            with httpx.Client(trust_env=False) as client:
                for _ in range(100):
                    try:
                        assert client.get(f"http://127.0.0.1:{port}/healthz").is_success
                        break
                    except httpx.TransportError:
                        time.sleep(0.1)
                else:
                    raise AssertionError("daemon did not start")
            # Align signing timestamps with the fixture's deterministic clock.
            subprocess.run(
                [*command, "call", "binance", "/api/v3/time", "--public"],
                check=True,
                capture_output=True,
                timeout=10,
            )
            result = subprocess.run(read, capture_output=True, timeout=10)
            assert result.returncode == 0, result.stderr.decode()
            payload = json.loads(result.stdout)
            assert payload["ok"] and payload["resource"] == "orders"
            assert payload["items"] == [order(), order("BTCUSDT"), order(conditional=True)]
            assert b"/papi/v1/um/openOrders" in result.stderr
            assert b"/papi/v1/um/algo/openAlgoOrders" in result.stderr
            filtered = subprocess.run(
                [*read, "--symbol", "UVXYUSDT"], capture_output=True, timeout=10, check=True
            )
            assert json.loads(filtered.stdout)["items"] == [order(), order(conditional=True)]
            cached = subprocess.run(
                [*command, "read", "binance", "orders"], capture_output=True, timeout=10
            )
            assert cached.returncode != 0 and b"requires --live" in cached.stderr
            (tmp_path / "denied-endpoints.json").write_text(
                json.dumps(["/papi/v1/um/algo/openAlgoOrders"])
            )
            denied = subprocess.run(read, capture_output=True, timeout=10)
            assert denied.returncode == 1
            failure = json.loads(denied.stdout)
            assert not failure["ok"] and failure["items"] == []
            assert failure["purpose"] == "conditional_orders" and failure["status"] == 401
        finally:
            daemon.terminate()
            daemon.wait(timeout=15)


def test_actual_cli_reads_held_options_and_discovers_and_quotes_chains(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = tmp_path / "folio.toml"
    config.write_text(f"""[server]
port = {port}
[storage]
path = "state"
[connections.ibkr]
provider = "ibkr"
ibkr_config = "ibkr.toml"
""")
    (tmp_path / "ibkr.toml").write_text("[tws]\nrequest_timeout_seconds = 0.25\n")
    command = [str(Path(sys.executable).parent / "folio"), "--config", str(config)]
    with (tmp_path / "daemon.log").open("w") as log:
        daemon = subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).with_name("folio_ibkr_fixture.py")),
                "--config",
                str(config),
            ],
            stdout=log,
            stderr=log,
            cwd=tmp_path,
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
                    raise AssertionError("Folio did not start")

            def read(resource, *args):
                result = subprocess.run(
                    [*command, "read", "ibkr", resource, *args],
                    capture_output=True,
                    timeout=15,
                )
                assert result.returncode == 0, result.stderr.decode() + result.stdout.decode()
                return json.loads(result.stdout), result.stderr

            definitions, _ = read("option-chains", "--live", "--symbol", "XXI")
            assert definitions["items"][0]["expirations"] == ["20280121"]
            trades, stderr = read("trades", "--live", "--symbol", "XXI", "--verbose")
            assert trades["ok"] and trades["source"] == "live"
            assert [row["quantity"] for row in trades["items"]] == ["1", "2"]
            assert [row["price"] for row in trades["items"]] == ["4.1", "4.25"]
            assert trades["items"][0]["contract"]["multiplier"] == "100"
            assert trades["items"][0]["account"] == "account"
            assert trades["items"][0]["time"] == "20261202 10:15:00 US/Eastern"
            assert not trades["scope"]["history_complete"]
            assert not trades["scope"]["commissions_included"]
            assert b"/v1/executions" in stderr
            assert b"DU424242" not in stderr
            empty, _ = read("trades", "--live", "--symbol", "MSTR")
            assert empty["items"] == [] and not empty["scope"]["history_complete"]
            cached_trades = subprocess.run(
                [*command, "read", "ibkr", "trades"], capture_output=True, timeout=10
            )
            assert cached_trades.returncode != 0 and b"requires --live" in cached_trades.stderr
            held, stderr = read("options", "--live", "--timeout-seconds", "3", "--verbose")
            assert held["ok"] and held["resource"] == "options"
            assert held["scope"]["selection"] == "portfolio" and len(held["items"]) == 2
            assert held["items"][0]["snapshot"]["implied_volatility"]["source"] == "model"
            assert b"live_read_completed" in stderr
            assert b"/v1/options/portfolio-snapshot" in stderr
            chain, _ = read(
                "options",
                "--live",
                "--symbol",
                "XXI",
                "--expiration",
                "20280121",
                "--strike-min",
                "2.5",
                "--strike-max",
                "5",
                "--market-data-type",
                "delayed",
                "--timeout-seconds",
                "3",
                "--max-contracts",
                "4",
                "--max-concurrency",
                "2",
            )
            assert len(chain["items"]) == 4 and chain["scope"]["selection"] == "chain"
            assert chain["summary"]["requested_market_data_type"] == "delayed"
            history, stderr = read(
                "volatility-history",
                "--live",
                "--symbol",
                "XXI",
                "--duration",
                "6 M",
                "--until",
                "2026-08-26",
                "--verbose",
            )
            assert history["ok"] and history["resource"] == "volatility-history"
            assert len(history["items"]) == 2
            assert history["items"][0]["data_type"] == "OPTION_IMPLIED_VOLATILITY"
            assert history["items"][1]["data_type"] == "HISTORICAL_VOLATILITY"
            assert history["summary"]["duration"] == "6 M"
            assert history["summary"]["end"] == "2026-08-26T00:00:00Z"
            assert b"/v1/volatility/history" in stderr
            for args, error in [
                (["trades", "--live", "--since", "2026-12-01"], b"history filters"),
                (["trades", "--live", "--market-data-type", "auto"], b"quote filters"),
                (["options"], b"requires --live"),
                (["positions", "--market-data-type", "auto"], b"require --live"),
                (["options", "--live", "--symbol", "XXI"], b"both --symbol and --expiration"),
                (["options", "--live", "--max-concurrency", "100"], b"less than or equal to 40"),
                (["volatility-history", "--symbol", "XXI"], b"requires --live"),
                (["volatility-history", "--live"], b"requires --symbol"),
                (["positions", "--duration", "6 M"], b"require --live"),
            ]:
                invalid = subprocess.run(
                    [*command, "read", "ibkr", *args], capture_output=True, timeout=10
                )
                assert invalid.returncode != 0
                assert error in invalid.stdout + invalid.stderr
        finally:
            daemon.terminate()
            daemon.wait(timeout=15)
