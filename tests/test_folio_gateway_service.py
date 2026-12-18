from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from zond_admin import admin_request

from folio.config import Settings
from folio.configure import recipient_config
from folio.gateway_service import GatewayService
from ibkr_tws_http.config import TwsConfig


def wait(predicate, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := predicate():
            return value
        time.sleep(0.05)
    raise AssertionError("service did not reach expected state")


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def control(*args):
    return subprocess.run(
        ["systemctl", "--user", *args], capture_output=True, text=True, timeout=20
    )


def read_ready(client, resource="accounts"):
    def read():
        result = client.get(f"/v1/connections/ibkr/live/{resource}")
        body = result.json()
        if not body["ok"]:
            assert body["error"]["error_code"] in {"login_required", "gateway_failed"}, body
        return result if body["ok"] else None

    return wait(read)


@pytest.fixture
def service(tmp_path):
    if control("show-environment").returncode:
        pytest.skip("requires a systemd user manager")
    api, http = port(), port()
    while api == http:
        http = port()
    ibkr = tmp_path / "ibkr.toml"
    ibkr.write_text(f"""[tws]
port = {api}
connect_timeout_seconds = 0.1
request_timeout_seconds = 0.5
reconnect_delay_seconds = 0.1
""")
    config = tmp_path / "folio.toml"
    config.write_text(f"""[server]
port = {http}
[storage]
path = "state"
[zond]
socket = "{tmp_path}/run/credential.sock"
[connections.ibkr]
provider = "ibkr"
ibkr_config = "ibkr.toml"
[connections.ibkr.gateway]
mode = "paper"
settings_dir = "gateway"
startup_timeout_seconds = 30
""")
    (tmp_path / ".env.local").write_text(
        "IBKR_USERNAME=fixture-user\nIBKR_PASSWORD=fixture-password\n"
    )
    unit = f"folio-test-{uuid.uuid4().hex}.service"
    fixture = Path(__file__).with_name("ibkr_gateway_fixture.py")
    root = f"http://127.0.0.1:{http}"
    client = httpx.Client(base_url=root, trust_env=False, timeout=40)
    gateway_unit = f"folio-ibgateway-{api}.service"

    def healthy():
        try:
            return client.get("/healthz").is_success
        except httpx.TransportError:
            return False

    def launch():
        result = subprocess.run(
            [
                "systemd-run",
                "--user",
                "--quiet",
                "--collect",
                "--service-type=exec",
                f"--unit={unit}",
                f"--working-directory={tmp_path}",
                "--property=TimeoutStopSec=10",
                "--property=KillMode=control-group",
                sys.executable,
                str(fixture),
                "--persistent-daemon",
                "--config",
                str(config),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        wait(healthy)

    def restart():
        result = control("restart", unit)
        assert result.returncode == 0, result.stderr
        wait(healthy)

    try:
        yield config, client, launch, restart, unit, gateway_unit
    finally:
        # The transient Gateway unit may already have been collected.
        control("stop", unit)
        control("stop", gateway_unit)
        client.close()


def test_systemd_restart_and_crash_preserve_gateway_and_reconnect(service):
    config, client, launch, restart, unit, gateway_unit = service
    directory = config.parent / "gateway"
    launch()
    assert not directory.exists()  # Gateway remains on demand.
    first = read_ready(client)
    assert first.json()["ok"], first.text
    pid = int((directory / "launches").read_text())
    child = int((directory / "child").read_text())
    gateway_cgroup = Path(f"/proc/{pid}/cgroup").read_text()
    assert gateway_unit in gateway_cgroup and unit not in gateway_cgroup
    for crash in (False, True):
        if crash:
            assert control("kill", "--signal=SIGKILL", unit).returncode == 0
            wait(
                lambda: control("show", "--property=MainPID", "--value", unit).stdout.strip() == "0"
            )
            launch()
        else:
            restart()
        result = client.get("/v1/connections/ibkr/live/positions")
        assert result.json()["ok"], result.text
        assert (directory / "launches").read_text().splitlines() == [str(pid)]
        assert Path(f"/proc/{pid}").exists() and Path(f"/proc/{child}").exists()

    # A changed account mode must not silently reuse the previous authenticated session.
    config.write_text(config.read_text().replace('mode = "paper"', 'mode = "live"'))
    restart()
    mismatch = client.get("/v1/connections/ibkr/live/accounts").json()
    assert mismatch["error"]["error_code"] == "gateway_failed"
    assert "configuration changed" in mismatch["error"]["detail"]
    assert (directory / "launches").read_text().splitlines() == [str(pid)]
    config.write_text(config.read_text().replace('mode = "live"', 'mode = "paper"'))
    restart()

    # Gateway crashes are recovered on the next read, not by restarting Folio.
    os.killpg(pid, signal.SIGKILL)
    wait(lambda: not client.get("/v1/status").json()["tws_connected"])
    result = read_ready(client)
    assert result.json()["ok"], result.text
    assert len((directory / "launches").read_text().splitlines()) == 2
    latest = int((directory / "launches").read_text().splitlines()[-1])
    assert control("stop", gateway_unit).returncode == 0
    wait(lambda: not Path(f"/proc/{latest}").exists())


def test_failed_supervisor_startup_cleans_gateway_and_retries(service):
    config, client, launch, *_ = service
    config.write_text(
        config.read_text().replace("startup_timeout_seconds = 30", "startup_timeout_seconds = 1")
    )
    directory = config.parent / "gateway"
    directory.mkdir()
    hold = directory / "hold"
    hold.touch()
    launch()
    first = client.get("/v1/connections/ibkr/live/accounts").json()
    assert first["error"]["error_code"] == "login_required"
    wait(lambda: (directory / "launches").exists())
    pid = int((directory / "launches").read_text())
    child = int((directory / "child").read_text())
    wait(lambda: not Path(f"/proc/{pid}").exists())
    wait(lambda: not Path(f"/proc/{child}").exists())
    hold.unlink()
    second = read_ready(client)
    assert second.json()["ok"], second.text
    assert len((directory / "launches").read_text().splitlines()) == 2


def test_retry_reports_failed_zond_form_and_starts_a_fresh_login(service):
    config, client, launch, *_ = service
    config.write_text(
        config.read_text().replace(
            'provider = "ibkr"', 'provider = "ibkr"\ncredential_adapter = true'
        )
    )
    credentials = config.parent / ".env.local"
    original = credentials.read_text()
    credentials.write_text("IBKR_USERNAME=fixture-user\n")
    directory = config.parent / "gateway"
    launch()
    path = "/v1/connections/ibkr/live/positions"
    assert client.get(path).json()["error"]["error_code"] == "login_required"
    wait(lambda: (directory / "launches").exists())
    pid = int((directory / "launches").read_text())
    wait(lambda: not Path(f"/proc/{pid}").exists())

    credentials.write_text(original)
    hold = directory / "hold"
    hold.touch()

    def retry_error():
        error = client.get(path).json()["error"]
        return error if "previous" in error["detail"] else None

    retry = wait(retry_error)
    assert retry["error_code"] == "login_required"
    assert "Zond credential API" in retry["detail"]
    assert "fixture-user" not in retry["detail"]
    wait(lambda: (directory / "submitted").exists())
    assert "Zond credential API" not in client.get(path).json()["error"]["detail"]
    hold.unlink()
    assert read_ready(client).json()["ok"]
    assert len((directory / "launches").read_text().splitlines()) == 2


def test_unauthenticated_reads_fail_fast_while_login_continues(service):
    config, client, launch, *_ = service
    directory = config.parent / "gateway"
    directory.mkdir()
    hold = directory / "hold"
    hold.touch()
    launch()
    started = time.monotonic()
    first = client.get("/v1/connections/ibkr/live/accounts").json()
    cold_seconds = time.monotonic() - started
    assert cold_seconds < 5, first  # Includes cold systemd startup.
    assert first["error"]["error_code"] == "login_required"
    assert "IBKR is not authenticated" in first["error"]["detail"]
    wait(lambda: (directory / "submitted").exists())
    pid = int((directory / "launches").read_text())
    with ThreadPoolExecutor(4) as pool:
        started = time.monotonic()
        replies = list(
            pool.map(
                client.get,
                [
                    f"/v1/connections/ibkr/live/{resource}"
                    for resource in ("accounts", "balances", "positions", "trades")
                ],
            )
        )
    warm_seconds = time.monotonic() - started
    assert warm_seconds < 2, [reply.text for reply in replies]
    for reply in replies:
        body = reply.json()
        assert body["error"]["error_code"] == "login_required", body
        assert "IBKR is not authenticated" in body["error"]["detail"]
    started = time.monotonic()
    cli = subprocess.run(
        [
            str(Path(sys.executable).parent / "folio"),
            "--config",
            str(config),
            "read",
            "ibkr",
            "positions",
            "--live",
        ],
        capture_output=True,
        text=True,
        timeout=3,
    )
    cli_seconds = time.monotonic() - started
    assert cli.returncode == 1, cli.stdout + cli.stderr
    assert "IBKR is not authenticated" in cli.stdout + cli.stderr
    print(
        f"Unauthenticated read: cold={cold_seconds:.3f}s; "
        f"four concurrent={warm_seconds:.3f}s; CLI={cli_seconds:.3f}s"
    )
    assert Path(f"/proc/{pid}").exists()
    assert (directory / "launches").read_text().splitlines() == [str(pid)]
    hold.unlink()
    assert read_ready(client).json()["ok"]
    assert (directory / "launches").read_text().splitlines() == [str(pid)]


@pytest.mark.skipif(not os.environ.get("FOLIO_TEST_ZONDD"), reason="requires FOLIO_TEST_ZONDD")
def test_pending_login_and_followup_survive_folio_restart(service):
    config, client, launch, restart, unit, gateway_unit = service
    config.write_text(
        config.read_text().replace(
            'provider = "ibkr"', 'provider = "ibkr"\ncredential_adapter = true'
        )
    )
    (config.parent / ".env.local").write_text("IBKR_USERNAME=fixture-user\n")
    directory = config.parent / "gateway"
    directory.mkdir()
    (directory / "auth_followup").touch()
    settings = Settings.load(config)
    zond_config = config.parent / "zond.toml"
    zond_config.write_text(
        recipient_config(f'runtime_dir = "{config.parent}/run"\n', config, {}, settings)
    )
    zond_config.chmod(0o600)

    def request(body):
        return admin_request(config.parent / "run", body)

    def pending():
        return request({"method": "pending"})["interactions"]

    def read():
        try:
            return client.get("/v1/connections/ibkr/live/accounts")
        except httpx.TransportError:
            return None  # The request belongs to the daemon being restarted.

    with (config.parent / "zond.log").open("w+") as log:
        broker = subprocess.Popen(
            [os.environ["FOLIO_TEST_ZONDD"], "serve", "--config", str(zond_config)],
            stdout=log,
            stderr=log,
        )
        try:
            wait(lambda: (config.parent / "run/credential.sock").exists())
            launch()
            with ThreadPoolExecutor(1) as pool:
                reading = pool.submit(read)
                challenge = wait(pending)[0]
                assert [f["id"] for f in challenge["fields"]] == ["password"]
                result = reading.result(timeout=2).json()
                assert result["error"]["error_code"] == "login_required"
                assert "IBKR is not authenticated" in result["error"]["detail"]
                restart()
                assert pending()[0]["challenge_id"] == challenge["challenge_id"]
                request(
                    {
                        "method": "answer_interaction",
                        "challenge_id": challenge["challenge_id"],
                        "values": {"password": "fixture-password"},
                    }
                )
                followup = wait(pending)[0]
                assert followup["context"]["step"] == "gateway_dialog"
                result = read().json()
                assert result["error"]["error_code"] == "login_required"
                restart()
                assert pending()[0]["challenge_id"] == followup["challenge_id"]
                request(
                    {
                        "method": "answer_interaction",
                        "challenge_id": followup["challenge_id"],
                        "values": {"auth_input_1": "fixture-code", "auth_action": "Submit"},
                    }
                )
                result = read_ready(client)
                assert result.json()["ok"], result.text
                assert len((directory / "launches").read_text().splitlines()) == 1
                wait(lambda: not pending())
                logs = json.dumps(client.get("/v1/connections/ibkr/logs").json())
                assert "fixture-password" not in logs and "fixture-code" not in logs
        finally:
            control("stop", unit, gateway_unit)
            broker.terminate()
            broker.wait(timeout=10)


def test_no_systemd_manager_does_not_fall_back_to_owned_gateway(tmp_path, monkeypatch):
    from folio.config import Connection, GatewaySettings
    from folio.gateway import GatewayFailed

    connection = Connection("ibkr", "ibkr", gateway=GatewaySettings("paper", tmp_path))
    settings = Settings(tmp_path, (connection,), config_path=tmp_path / "folio.toml")
    gateway = GatewayService(settings, connection, TwsConfig())

    async def unavailable(*args, **kwargs):
        raise FileNotFoundError("systemd-run")

    async def absent(*args):
        return None

    monkeypatch.setattr(asyncio, "create_subprocess_exec", unavailable)
    monkeypatch.setattr(gateway, "request", absent)
    monkeypatch.setattr(gateway, "listening", absent)
    with pytest.raises(GatewayFailed, match="Could not contact"):
        asyncio.run(gateway.ensure(lambda: False))
