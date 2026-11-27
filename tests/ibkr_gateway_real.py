"""Installed Gateway E2E, invoked inside an isolated network namespace."""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from folio import credentials
from folio.config import Settings
from folio.gateway import GatewayProcess
from folio.ibkr import IbkrConnector
from folio.service import create_app

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "adapters/ibgateway/test/monkeypatch.py"


def wait(predicate, base):
    for _ in range(600):
        failure = base / "patch-failed"
        assert not failure.exists(), failure.read_text() if failure.exists() else ""
        if value := predicate():
            return value
        time.sleep(0.1)
    raise AssertionError("installed Gateway did not reach expected state")


def group_pids(group):
    result = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            fields = entry.joinpath("stat").read_text().split(") ", 1)[1].split()
            if int(fields[2]) == group and fields[0] != "Z":
                result.append(int(entry.name))
        except FileNotFoundError:
            pass
    return result


def main():
    base = Path(sys.argv[1])
    mode = sys.argv[3]
    assert mode in {"paper", "live"}
    assert os.readlink("/proc/self/ns/net") != sys.argv[2], "requires a private network namespace"
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    links = json.loads(subprocess.check_output(["ip", "-j", "link", "show"]))
    assert [link["ifname"] for link in links] == ["lo"]
    spec = importlib.util.spec_from_file_location("gateway_patch", SCRIPT)
    patch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(patch)
    patch.build_patch()
    (base / "real-api").touch()
    (base / "gateway-mode").write_text(mode)
    credentials.DEFAULT_ENV_FILE = base / ".env.local"
    credentials.DEFAULT_ENV_FILE.write_text(
        "IBKR_USERNAME=test-user\nIBKR_PASSWORD=test-gateway-password\n"
    )
    ibkr = base / "ibkr.toml"
    ibkr.write_text("""[tws]
port = 14002
connect_timeout_seconds = 0.2
request_timeout_seconds = 1
reconnect_delay_seconds = 0.2
""")
    settings = Settings.from_data(
        {
            "storage": {"path": str(base / "folio")},
            "connections": {
                "ibkr": {
                    "provider": "ibkr",
                    "ibkr_config": str(ibkr),
                    "gateway": {
                        "mode": mode,
                        "settings_dir": str(base / "settings"),
                        "startup_timeout_seconds": 120,
                    },
                }
            },
        },
        base / "folio.toml",
    )
    launches = []

    def command(self):
        launches.append(self)
        return [sys.executable, str(SCRIPT), "launch", str(base)]

    GatewayProcess.command = command
    connector = IbkrConnector(settings.connection("ibkr"), settings=settings)
    gateway = connector.app.state.gateway._gateway
    with (
        TestClient(create_app(settings, connectors={"ibkr": connector})) as client,
        ThreadPoolExecutor(1) as pool,
    ):
        assert not client.get("/v1/status").json()["tws_connected"]
        assert not launches
        # Exercise Folio's readiness path without inventing account data for the offline session.
        future = pool.submit(client.portal.call, gateway._connected_client)
        wait(lambda: (base / "submitted").exists(), base)
        assert not future.done(), "API became ready before simulated mobile approval"

        def stages():
            return [
                row["fields"]
                for row in client.get("/v1/connections/ibkr/logs").json()["items"]
                if row["event"] == "gateway_login_stage"
            ]

        wait(lambda: any(row["stage"] == "credentials_submitted" for row in stages()), base)
        (base / "show-modal").touch()
        wait(lambda: any(row["ui"] == "modal_dialog" for row in stages()), base)
        assert not future.done(), "adapter must not dismiss the blocking dialog"
        (base / "dismiss-modal").touch()
        (base / "accept-mfa").touch()
        connected = future.result(timeout=90)
        assert gateway.process.ready
        status = client.get("/v1/status").json()
        assert status["tws_connected"] and status["server_version"] >= 178, status
        wait(lambda: (base / "api-settings").read_text().strip() == "14002 true true", base)
        observed = {row["stage"] for row in stages()}
        assert {
            "opening_api_settings",
            "saving_api_settings",
            "verifying_api_settings",
            "ready",
        } <= observed, observed
        logs = json.dumps(client.get("/v1/connections/ibkr/logs").json()["items"])
        assert "test-gateway-password" not in logs and "test-user" not in logs
        assert client.portal.call(gateway._connected_client) is connected
        assert len(launches) == 1
        group = launches[0].process.pid
        pids = group_pids(group)
        assert len(pids) >= 3, pids  # xvfb-run, Xvfb, and the installed Java Gateway.
        with (base / "settings/.folio-gateway.lock").open("r+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError("settings lock did not survive Gateway exec")
    wait(lambda: not group_pids(group), base)
    print("Installed Gateway launched on demand, authenticated offline, reused, and cleaned up.")


if __name__ == "__main__":
    main()
