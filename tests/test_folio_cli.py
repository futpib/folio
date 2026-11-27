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
