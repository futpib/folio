from __future__ import annotations

import asyncio
import json
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from ibkr_gateway_fixture import command

from folio.config import Settings
from folio.configure import recipient_config
from folio.gateway import GatewayProcess
from folio.models import Record, Snapshot
from folio.service import create_app
from folio.store import Store


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait(predicate):
    for _ in range(200):
        if value := predicate():
            return value
        time.sleep(0.05)
    raise AssertionError("Gateway did not reach expected state")


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1][0] != "Z"
    except FileNotFoundError:
        return False


@pytest.fixture
def configured(tmp_path, monkeypatch):
    # Exercise the process supervisor directly here; separate service/restart
    # coverage lives in test_folio_gateway_service.py.
    monkeypatch.setattr("folio.ibkr.GatewayService", GatewayProcess)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setattr(GatewayProcess, "command", command)
    api_port = free_port()
    http_port = free_port()
    while http_port == api_port:
        http_port = free_port()
    ibkr = tmp_path / "ibkr.toml"
    ibkr.write_text(f"""[tws]
port = {api_port}
connect_timeout_seconds = 0.1
request_timeout_seconds = 0.5
reconnect_delay_seconds = 0.1
""")
    config = tmp_path / "folio.toml"
    config.write_text(f"""[server]
port = {http_port}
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
startup_timeout_seconds = 5
""")
    env = tmp_path / ".env.local"
    env.write_text("IBKR_USERNAME=fixture-user\nIBKR_PASSWORD=fixture-password\n")
    return config, tmp_path / "gateway"


def test_live_reads_launch_once_reuse_and_cleanup_but_cached_status_stay_passive(configured):
    config, directory = configured
    settings = Settings.load(config)
    with TestClient(create_app(settings)) as client:
        assert client.get("/healthz").is_success
        assert not client.get("/v1/status").json()["tws_connected"]
        assert client.get("/v1/connections/ibkr/records/positions").json()["snapshot"] is None
        assert not directory.exists()
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: client.get("/v1/positions"), range(4)))
        assert all(result.status_code == 200 for result in results)
        assert client.get("/v1/connections/ibkr/live/positions").json()["ok"]
        job = client.post("/v1/connections/ibkr/sync", json={}).json()
        result = wait(
            lambda: (
                value
                if (value := client.get(f"/v1/jobs/{job['id']}").json())["state"]
                not in {"queued", "running"}
                else None
            )
        )
        assert result["state"] == "completed", result
        assert len(directory.joinpath("launches").read_text().splitlines()) == 1
        pid = int(directory.joinpath("launches").read_text())
        child = int(directory.joinpath("child").read_text())
        assert alive(pid) and alive(child)
    wait(lambda: not alive(pid) and not alive(child))


def test_live_read_after_gateway_crash_restarts_on_demand(configured):
    config, directory = configured
    with TestClient(create_app(Settings.load(config))) as client:
        assert client.get("/v1/accounts").is_success
        pid = int(directory.joinpath("launches").read_text())
        os.killpg(pid, signal.SIGKILL)
        wait(lambda: not client.get("/v1/status").json()["tws_connected"])
        assert client.get("/v1/accounts").is_success
        assert len(directory.joinpath("launches").read_text().splitlines()) == 2


def test_managed_gateway_waits_for_verified_settings_after_api_connects(configured):
    config, directory = configured
    directory.mkdir()
    waiting = directory / "hold_ready"
    waiting.touch()
    with TestClient(create_app(Settings.load(config))) as client, ThreadPoolExecutor(1) as pool:
        future = pool.submit(client.get, "/v1/connections/ibkr/live/accounts")
        try:
            wait(lambda: client.get("/v1/status").json()["tws_connected"])
            with pytest.raises(TimeoutError):
                future.result(timeout=0.3)
        finally:
            waiting.unlink()
        assert future.result(timeout=5).json()["ok"]


def test_login_diagnostics_are_visible_before_live_read_finishes(configured, capsys):
    config, directory = configured
    directory.mkdir()
    hold = directory / "hold"
    hold.touch()
    with TestClient(create_app(Settings.load(config))) as client, ThreadPoolExecutor(1) as pool:
        future = pool.submit(client.get, "/v1/connections/ibkr/live/accounts")
        try:

            def diagnostic_rows():
                return [
                    row
                    for row in client.get("/v1/connections/ibkr/logs").json()["items"]
                    if row["event"] == "gateway_login_stage"
                    and row["fields"]["stage"] == "waiting_login_completion"
                ]

            rows = wait(diagnostic_rows)
            assert not future.done()
            assert len(rows) == 1
            assert rows[0]["fields"]["ui"] == "modal_dialog"
            assert rows[0]["fields"]["pid"] == int((directory / "launches").read_text())
            assert "gateway_login_stage" in capsys.readouterr().err
        finally:
            hold.unlink()
        assert future.result(timeout=5).json()["ok"]
        logs = json.dumps(client.get("/v1/connections/ibkr/logs").json()["items"])
        assert "fixture-password" not in logs and "fixture-user" not in logs


@pytest.mark.parametrize("invalid", ["bad_diagnostic", "bad_prompt_issue"])
def test_unknown_diagnostic_is_not_copied_into_errors_or_logs(configured, capsys, invalid):
    config, directory = configured
    directory.mkdir()
    (directory / invalid).touch()
    with TestClient(create_app(Settings.load(config))) as client:
        result = client.get("/v1/connections/ibkr/live/accounts").json()
        assert result["error"]["error_code"] == "gateway_failed"
        logs = client.get("/v1/connections/ibkr/logs").json()["items"]
        assert any(row["event"] == "gateway_login_failed" for row in logs)
        assert "fixture-password" not in json.dumps([result, logs]) + capsys.readouterr().err


@pytest.mark.parametrize("issue", ["checkbox", "multiple_dialogs"])
def test_unsupported_prompt_reports_fixed_reason(configured, capsys, issue):
    config, directory = configured
    directory.mkdir()
    (directory / "unsupported_prompt").write_text(issue)
    with TestClient(create_app(Settings.load(config))) as client:
        result = client.get("/v1/connections/ibkr/live/accounts").json()
        assert result["error"]["error_code"] == "login_required"
        assert f"Prompt issue: {issue}." in result["error"]["detail"]
        logs = client.get("/v1/connections/ibkr/logs").json()["items"]
        rejected = [
            row
            for row in logs
            if row["event"] == "gateway_login_stage"
            and row["fields"]["stage"] == "unsupported_auth_prompt"
        ]
        assert len(rejected) == 1
        assert rejected[0]["fields"]["prompt_issue"] == issue
        assert "fixture-password" not in json.dumps([result, logs]) + capsys.readouterr().err


@pytest.mark.parametrize("failure", ["crash", "missing_credentials", "hold"])
def test_failed_startup_reports_actionable_error_and_cleans_process(configured, failure):
    config, directory = configured
    directory.mkdir()
    directory.joinpath(failure).touch()
    if failure == "missing_credentials":
        config.with_name(".env.local").unlink()
    if failure == "hold":
        config.write_text(
            config.read_text().replace("startup_timeout_seconds = 5", "startup_timeout_seconds = 1")
        )
    with TestClient(create_app(Settings.load(config))) as client:
        result = client.get("/v1/connections/ibkr/live/accounts").json()
        assert result["ok"] is False and result["status"] == 503
        assert result["error"]["error_code"] in {"gateway_failed", "login_required"}
        assert "fixture-password" not in json.dumps(result)
        if failure == "hold":
            assert "waiting_login_completion" in result["error"]["detail"]
            assert "modal_dialog" in result["error"]["detail"]
            logs = client.get("/v1/connections/ibkr/logs").json()["items"]
            assert any(row["event"] == "gateway_startup_timeout" for row in logs)
        pid = int(directory.joinpath("launches").read_text())
        child = int(directory.joinpath("child").read_text())
        wait(lambda: not alive(pid) and not alive(child))


def test_open_port_is_not_readiness_and_never_starts_duplicate(configured):
    config, directory = configured
    config.write_text(
        config.read_text().replace("startup_timeout_seconds = 5", "startup_timeout_seconds = 1")
    )
    settings = Settings.load(config)
    from ibkr_tws_http.config import Settings as IbkrSettings

    port = IbkrSettings.load(config.with_name("ibkr.toml")).tws.port
    with socket.socket() as server:
        server.bind(("127.0.0.1", port))
        server.listen(100)
        with TestClient(create_app(settings)) as client:
            result = client.get("/v1/connections/ibkr/live/accounts").json()
            assert result["ok"] is False
            assert not directory.exists()


def test_existing_gateway_is_reused_and_left_running(configured):
    config, directory = configured
    from ibkr_tws_http.config import Settings as IbkrSettings

    settings = Settings.load(config)
    launcher = GatewayProcess(
        settings, settings.connection("ibkr"), IbkrSettings.load(config.with_name("ibkr.toml")).tws
    )
    external = subprocess.Popen(
        launcher.command(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
        text=True,
    )
    try:

        def reply(body):
            external.stdin.write(json.dumps(body) + "\n")
            external.stdin.flush()

        reply({"type": "ready"})
        for _ in range(2):
            assert select.select([external.stdout], [], [], 5)[0]
            assert json.loads(external.stdout.readline())["method"] == "status"
            reply({"type": "recorded"})
        with TestClient(create_app(settings)) as client:
            assert client.get("/v1/accounts").is_success
            assert len(directory.joinpath("launches").read_text().splitlines()) == 1
        assert external.poll() is None
    finally:
        os.killpg(external.pid, signal.SIGTERM)
        external.wait(timeout=5)


def test_exposure_denial_does_not_launch_gateway(configured):
    config, directory = configured
    ibkr = config.with_name("ibkr.toml")
    ibkr.write_text(ibkr.read_text() + '\n[exposure]\nfeatures=["status"]\n')
    with TestClient(create_app(Settings.load(config))) as client:
        assert client.get("/v1/positions").status_code == 403
        assert not directory.exists()


def test_cancelled_startup_cleans_child_and_releases_launch_lock(configured):
    config, directory = configured
    directory.mkdir()
    directory.joinpath("hold").touch()
    settings = Settings.load(config)
    from ibkr_tws_http.config import Settings as IbkrSettings

    async def run():
        process = GatewayProcess(
            settings,
            settings.connection("ibkr"),
            IbkrSettings.load(config.with_name("ibkr.toml")).tws,
        )
        task = asyncio.create_task(process.ensure(lambda: False))
        while not directory.joinpath("submitted").exists():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert process.process is None and process.lock_fd is None
        assert not alive(int(directory.joinpath("launches").read_text()))
        wait(lambda: not alive(int(directory.joinpath("child").read_text())))

    asyncio.run(run())


def test_standalone_cli_live_read_starts_gateway(configured):
    config, directory = configured
    fixture = Path(__file__).with_name("ibkr_gateway_fixture.py")
    settings = Settings.load(config)
    with config.with_name("daemon.log").open("w+") as log:
        process = subprocess.Popen(
            [sys.executable, str(fixture), "--config", str(config)],
            cwd=config.parent,
            stdout=log,
            stderr=log,
        )
        try:

            def healthy():
                try:
                    return httpx.get(
                        f"http://127.0.0.1:{settings.port}/healthz", trust_env=False
                    ).is_success
                except httpx.TransportError:
                    return False

            wait(healthy)
            result = subprocess.run(
                [
                    str(Path(sys.executable).parent / "folio"),
                    "--config",
                    str(config),
                    "read",
                    "ibkr",
                    "accounts",
                    "--live",
                    "--verbose",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert result.returncode == 0, result.stderr
            assert json.loads(result.stdout)["ok"]
            assert "gateway_starting" in result.stderr
            assert "DU424242" not in result.stdout and "fixture-password" not in result.stderr
            retained = subprocess.run(
                [
                    str(Path(sys.executable).parent / "folio"),
                    "--config",
                    str(config),
                    "logs",
                    "ibkr",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            assert retained.returncode == 0, retained.stderr
            assert "gateway_login_stage" in retained.stdout
            assert "fixture-password" not in retained.stdout
            log.flush()
            log.seek(0)
            journal = log.read()
            assert "gateway_login_stage" in journal and "fixture-password" not in journal
            pid = int(directory.joinpath("launches").read_text())
            child = int(directory.joinpath("child").read_text())
        finally:
            process.terminate()
            process.wait(timeout=15)
        wait(lambda: not alive(pid) and not alive(child))


def test_ibkr_setup_and_gateway_configuration_validation(configured):
    config, _ = configured
    settings = Settings.load(config)
    assert settings.connection("ibkr").gateway.mode == "paper"
    for old, new in (
        ('mode = "paper"', 'mode = "auto"'),
        ("startup_timeout_seconds = 5", "startup_timeout_seconds = true"),
    ):
        with pytest.raises(ValueError):
            Settings.from_data(tomllib.loads(config.read_text().replace(old, new)), config)
    result = subprocess.run(
        [
            str(Path(sys.executable).parent / "folio"),
            "--config",
            str(config),
            "setup",
            "ibkr",
            "--yes",
            "--configure-only",
            "--ibkr-gateway",
            "paper",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert Settings.load(config).connection("ibkr").credential_adapter


def test_gateway_mode_changes_invalidate_cached_account_data(configured):
    config, _ = configured
    settings = Settings.load(config)
    connection = settings.connection("ibkr")
    store = Store(settings.state_dir)
    store.register(connection)
    job = store.queue("ibkr", None)
    store.claim("ibkr")
    store.finish(
        job,
        Snapshot(
            records=[Record(id="paper", resource="accounts", data={"account": "paper"})],
            resources=["accounts"],
            complete=True,
            coverage="fixture",
        ),
        1,
    )
    store.register(connection)
    assert store.read("ibkr", "accounts", None, 100, 0)["items"]
    store.register(replace(connection, gateway=replace(connection.gateway, mode="live")))
    assert store.read("ibkr", "accounts", None, 100, 0)["snapshot"] is None


@pytest.mark.skipif(
    not os.environ.get("FOLIO_TEST_ZONDD"), reason="set FOLIO_TEST_ZONDD for Zond E2E"
)
@pytest.mark.parametrize("followup", [False, True])
def test_real_zond_login_decline_retry_missing_fields_and_cleanup(configured, followup):
    config, directory = configured
    config.write_text(
        config.read_text().replace(
            'provider = "ibkr"', 'provider = "ibkr"\ncredential_adapter = true'
        )
    )
    config.with_name(".env.local").write_text("IBKR_USERNAME=fixture-user\n")
    if followup:
        directory.mkdir()
        (directory / "auth_followup").touch()
    settings = Settings.load(config)
    zond_config = config.with_name("zond.toml")
    zond_config.write_text(
        recipient_config(f'runtime_dir = "{config.parent}/run"\n', config, {}, settings)
    )
    zond_config.chmod(0o600)

    def request(body):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(5)
            sock.connect(str(config.parent / "run/admin.sock"))
            stream = sock.makefile("rb")
            sock.sendall(b'{"handshake":1,"protocols":[2],"capabilities":[]}\n')
            assert json.loads(stream.readline())["protocol"] == 2
            sock.sendall((json.dumps({"version": 1, "id": 1, "body": body}) + "\n").encode())
            return json.loads(stream.readline())["body"]

    with config.with_name("zond.log").open("w+") as log:
        daemon = subprocess.Popen(
            [os.environ["FOLIO_TEST_ZONDD"], "serve", "--config", str(zond_config)],
            stdout=log,
            stderr=log,
        )
        try:
            wait(lambda: (config.parent / "run/credential.sock").exists())
            with TestClient(create_app(settings)) as client, ThreadPoolExecutor(1) as pool:
                attempts = [(None, None)]
                if followup:
                    attempts.append(({"password": "fixture-password"}, None))
                attempts.append(
                    (
                        {"password": "fixture-password"},
                        {"auth_input_1": "fixture-code", "auth_action": "Submit"},
                    )
                )
                for values, auth_values in attempts:
                    future = pool.submit(client.get, "/v1/connections/ibkr/live/accounts")
                    pending = wait(lambda: request({"method": "pending"})["interactions"])
                    assert len(pending) == 1
                    challenge = pending[0]
                    assert [field["id"] for field in challenge["fields"]] == ["password"]
                    assert "paper" in challenge["prompt"]
                    request(
                        {
                            "method": "answer_interaction",
                            "challenge_id": challenge["challenge_id"],
                            "values": values,
                        }
                    )
                    if followup and values is not None:
                        dialog = wait(lambda: request({"method": "pending"})["interactions"])[0]
                        assert dialog["prompt"] == "Fixture Gateway asks for a device code."
                        assert dialog["context"]["step"] == "gateway_dialog"
                        assert not future.done()
                        request(
                            {
                                "method": "answer_interaction",
                                "challenge_id": dialog["challenge_id"],
                                "values": auth_values,
                            }
                        )
                    result = future.result(timeout=10).json()
                    assert result["ok"] == (
                        values is not None and (not followup or auth_values is not None)
                    ), result
                    wait(lambda: not request({"method": "pending"})["interactions"])
                assert len(directory.joinpath("launches").read_text().splitlines()) == len(attempts)
                pid = int(directory.joinpath("launches").read_text().splitlines()[-1])
                os.killpg(pid, signal.SIGKILL)
                wait(lambda: not client.get("/v1/status").json()["tws_connected"])
                directory.joinpath("withdraw").touch()
                future = pool.submit(client.get, "/v1/connections/ibkr/live/accounts")
                wait(lambda: directory.joinpath("withdrawn").exists())
                wait(lambda: not request({"method": "pending"})["interactions"])
                assert not future.result(timeout=10).json()["ok"]
                directory.joinpath("withdraw").unlink()
                future = pool.submit(client.get, "/v1/connections/ibkr/live/accounts")
                wait(lambda: request({"method": "pending"})["interactions"])
                assert not future.result(timeout=10).json()["ok"]
                wait(lambda: not request({"method": "pending"})["interactions"])
                logs = client.get("/v1/connections/ibkr/logs").json()["items"]
                assert {"credentials_requested", "credentials_completed"} <= {
                    row["event"] for row in logs
                }
                assert "fixture-password" not in json.dumps(logs)
                assert "fixture-code" not in json.dumps(logs)
                assert "device code" not in json.dumps(logs)
            wait(lambda: not request({"method": "pending"})["interactions"])
            audit = json.dumps(request({"method": "actions", "limit": 100}))
            assert "fixture-password" not in audit
            assert "fixture-code" not in audit and "device code" not in audit
        finally:
            daemon.terminate()
            daemon.wait(timeout=10)
        log.seek(0)
        assert "fixture-password" not in log.read()


@pytest.mark.skipif(
    not os.environ.get("FOLIO_TEST_REAL_GATEWAY"),
    reason="set FOLIO_TEST_REAL_GATEWAY for installed Gateway E2E",
)
@pytest.mark.parametrize("mode", ["paper", "live", "interactive"])
def test_installed_gateway_on_demand_with_offline_login_and_real_settings(
    tmp_path, monkeypatch, mode
):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    if mode == "interactive" and not os.environ.get("FOLIO_TEST_ZONDD"):
        pytest.skip("set FOLIO_TEST_ZONDD for interactive installed Gateway E2E")
    script = Path(__file__).with_name("ibkr_gateway_real.py")
    command = ["unshare", "-Urn"]
    if mode == "interactive":
        # Keep host UIDs for Folio/Zond's credential-path ownership checks. Only network
        # setup runs privileged; the test and Gateway immediately drop to our normal UID.
        if (
            not shutil.which("sudo")
            or subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode
        ):
            pytest.skip("interactive Gateway E2E requires sudo for a network-only namespace")
        command = [
            "sudo",
            "-n",
            "unshare",
            "-n",
            "/bin/sh",
            "-c",
            'ip link set lo up && exec setpriv --reuid="$1" --regid="$2" '
            '--init-groups --no-new-privs -- "$3" "$4" "$5" "$6" "$7" "$8" "$9"',
            "gateway-test",
            str(os.getuid()),
            str(os.getgid()),
        ]
    result = subprocess.run(
        [
            *command,
            sys.executable,
            str(script),
            str(tmp_path),
            os.readlink("/proc/self/ns/net"),
            "live" if mode == "interactive" else mode,
            mode,
            os.environ.get("FOLIO_TEST_ZONDD", ""),
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "authenticated offline, reused, and cleaned up" in result.stdout
