"""Installed Gateway E2E, invoked inside an isolated network namespace."""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import pty
import select
import subprocess
import sys
import termios
import time
from contextlib import ExitStack
from pathlib import Path

from fastapi.testclient import TestClient
from zond_admin import admin_request

from folio import credentials
from folio import ibkr as ibkr_connector
from folio.config import Settings
from folio.configure import recipient_config
from folio.gateway import GatewayProcess
from folio.ibkr import IbkrConnector
from folio.service import create_app

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "adapters/ibgateway/test/monkeypatch.py"


class ReviewTerminal:
    """Drive the real review CLI through a controlling terminal, including hidden input."""

    def __init__(self, executable, runtime, base):
        self.base = base
        self.buffer = b""
        self.shown = b""
        self.legacy_review = False
        self.master, slave = pty.openpty()
        try:
            self.process = subprocess.Popen(
                [str(executable), "--runtime-dir", str(runtime), "review"],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
                preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
            )
        finally:
            os.close(slave)

    def read_until(self, text):
        marker = text.encode()
        deadline = time.monotonic() + 30
        while marker not in self.buffer:
            assert self.process.poll() is None, self.shown.decode(errors="replace")
            assert time.monotonic() < deadline, self.shown.decode(errors="replace")
            if select.select([self.master], [], [], 0.1)[0]:
                data = os.read(self.master, 65536)
                self.buffer += data
                self.shown += data
        end = self.buffer.index(marker) + len(marker)
        result, self.buffer = self.buffer[:end], self.buffer[end:]
        return result.decode()

    def answer(self, form, values):
        shown = self.read_until("quit [q]: ")
        os.write(self.master, b"a\n")
        for field in form["fields"]:
            value = values.get(field["id"], "")
            if (choices := field.get("choices")) and not self.legacy_review:
                shown += self.read_until(f"Choose 1-{len(choices)}")
                shown += self.read_until(": ")
                value = str(choices.index(value) + 1) if value else "0"
            else:
                shown += self.read_until(field["label"] + " (input hidden): ")
                self.legacy_review |= "Application-supplied form: {" in shown
            # Older review clients show a JSON form after selecting Answer.
            assert (
                form["prompt"].replace("\n", "\r\n") in shown
                or json.dumps(form["prompt"], ensure_ascii=False) in shown
            ), repr(shown)
            wait(lambda: not termios.tcgetattr(self.master)[3] & termios.ECHO, self.base)
            os.write(self.master, (value + "\n").encode())
        self.read_until("credential_answered" if self.legacy_review else "Answered challenge:")

    def close(self):
        self.process.terminate()
        try:
            self.process.wait(timeout=5)
        finally:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait(timeout=5)
            os.close(self.master)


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
    interactive = len(sys.argv) > 4 and sys.argv[4] == "interactive"
    assert mode in {"paper", "live"}
    assert os.readlink("/proc/self/ns/net") != sys.argv[2], "requires a private network namespace"
    if not interactive:
        subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    os.environ["XDG_RUNTIME_DIR"] = str(base / "runtime")
    links = json.loads(subprocess.check_output(["ip", "-j", "link", "show"]))
    assert [link["ifname"] for link in links] == ["lo"]
    spec = importlib.util.spec_from_file_location("gateway_patch", SCRIPT)
    patch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(patch)
    patch.build_patch()
    (base / "real-api").touch()
    (base / "gateway-mode").write_text(mode)
    if interactive:
        (base / "reject-credentials").touch()
    credentials.DEFAULT_ENV_FILE = base / ".env.local"
    credentials.DEFAULT_ENV_FILE.write_text(
        "IBKR_USERNAME=test-user\n"
        + ("" if interactive else "IBKR_PASSWORD=test-gateway-password\n")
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
            "zond": {"socket": str(base / "run/credential.sock")},
            "connections": {
                "ibkr": {
                    "provider": "ibkr",
                    "credential_adapter": interactive,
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
    ibkr_connector.GatewayService = GatewayProcess
    connector = IbkrConnector(settings.connection("ibkr"), settings=settings)
    gateway = connector.app.state.gateway._gateway

    def request(body):
        return admin_request(base / "run", body)

    def pending():
        return request({"method": "pending"})["interactions"]

    def answer(form, values):
        result = request(
            {"method": "answer_interaction", "challenge_id": form["challenge_id"], "values": values}
        )
        assert result["type"] == "credential_answered", result

    def action(form, label):
        field = next(field for field in form["fields"] if field["id"] == "auth_action")
        return next(choice for choice in field["choices"] if choice.split(": ", 1)[1] == label)

    with ExitStack() as stack:
        if interactive:
            config = base / "zond.toml"
            config.write_text(
                recipient_config(f'runtime_dir = "{base}/run"\n', base / "folio.toml", {}, settings)
            )
            config.chmod(0o600)
            log = stack.enter_context((base / "zond.log").open("w+"))
            daemon = subprocess.Popen(
                [sys.argv[5], "serve", "--config", str(config)],
                stdout=log,
                stderr=log,
            )

            def stop_daemon():
                daemon.terminate()
                daemon.wait(timeout=10)
                log.seek(0)
                assert "654321" not in log.read()

            stack.callback(stop_daemon)
            wait(lambda: (base / "run/credential.sock").exists(), base)
            review = ReviewTerminal(Path(sys.argv[5]).with_name("zondctl"), base / "run", base)
            stack.callback(review.close)
        client = stack.enter_context(
            TestClient(create_app(settings, connectors={"ibkr": connector}))
        )
        assert not client.get("/v1/status").json()["tws_connected"]
        assert not launches
        # Exercise Folio's readiness path without inventing account data for the offline session.
        future = client.portal.start_task_soon(gateway._connected_client)
        stack.callback(future.cancel)
        if interactive:
            form = wait(pending, base)[0]
            assert [field["id"] for field in form["fields"]] == ["password"]
            review.answer(form, {"password": "test-gateway-password"})
            wait(lambda: (base / "error-dismissed").exists(), base)
            form = wait(pending, base)[0]
            assert [field["id"] for field in form["fields"]] == ["username", "password"]
            assert "IBKR rejected" in form["prompt"]
            assert "passwords are case sensitive" in form["prompt"]
            assert "Previous Gateway message" in form["prompt"]
            assert "Answers are not saved to .env.local" in form["prompt"]
            assert not (base / "submitted").exists(), "rejected credentials were resubmitted"
            # A second rejection must also request a fresh answer, without restarting Gateway.
            (base / "reject-credentials").touch()
            review.answer(form, {"username": "test-user", "password": "test-gateway-password"})
            form = wait(pending, base)[0]
            assert [field["id"] for field in form["fields"]] == ["username", "password"]
            assert "IBKR rejected" in form["prompt"]
            for title, detail, guidance in [
                (
                    "Authentication failed",
                    "The security code expired. Request a new code.",
                    "Sign-in did not complete",
                ),
                (
                    "Login failed",
                    "Too many failed login attempts. Please wait before retrying.",
                    "before retrying",
                ),
                (
                    "Login failed",
                    "You have been locked out. Contact Customer Service.",
                    "account-recovery",
                ),
                (
                    "Login failed",
                    "Your password has expired and must be reset.",
                    "Reset the expired password",
                ),
                (
                    "Connection to server failed",
                    "Check connectivity before trying again.",
                    "Sign-in did not complete",
                ),
            ]:
                (base / "reject-authentication").write_text(title + "\n" + detail)
                review.answer(form, {"username": "test-user", "password": "test-gateway-password"})
                form = wait(pending, base)[0]
                assert detail in form["prompt"] and guidance in form["prompt"]
                review.answer(form, {"auth_action": action(form, "OK")})
                form = wait(pending, base)[0]
                assert [field["id"] for field in form["fields"]] == ["username", "password"]
                assert "Gateway returned to login" in form["prompt"]
                assert (
                    detail in form["prompt"] and "IBKR rejected the username" not in form["prompt"]
                )
                assert not (base / "submitted").exists(), "retry must require another review"
            (base / "cancel-authentication").touch()
            review.answer(form, {"username": "test-user", "password": "test-gateway-password"})
            form = wait(pending, base)[0]
            review.answer(form, {"auth_action": action(form, "Cancel")})
            form = wait(pending, base)[0]
            assert "Gateway returned to login" in form["prompt"]
            review.answer(form, {"username": "test-user", "password": "test-gateway-password"})
        wait(lambda: (base / "submitted").exists(), base)
        assert not future.done(), "API became ready before simulated mobile approval"

        def stages():
            return [
                row["fields"]
                for row in client.get("/v1/connections/ibkr/logs").json()["items"]
                if row["event"] == "gateway_login_stage"
            ]

        wait(lambda: any(row["stage"] == "credentials_submitted" for row in stages()), base)
        if interactive:
            assert sum(row["stage"] == "credentials_rejected" for row in stages()) >= 2
            for withdrawn in (True, False):
                (base / "show-conflict").touch()
                form = wait(pending, base)[0]
                assert "sign out" in form["prompt"]
                assert not (base / "takeover-approved").exists(), (
                    "takeover requires explicit choice"
                )
                assert not future.done()
                if withdrawn:
                    (base / "hide-auth").touch()
                    wait(lambda: not pending(), base)
                else:
                    answer(form, {"auth_action": action(form, "Yes")})
                    wait(lambda: (base / "takeover-approved").exists(), base)
            (base / "show-code").touch()
            form = wait(pending, base)[0]
            assert any(field["id"] == "auth_input_1" for field in form["fields"])
            answer(form, {"auth_input_1": "654321", "auth_action": action(form, ">")})
            wait(lambda: (base / "code-submitted").exists(), base)
            wait(lambda: not pending(), base)
            (base / "show-mobile-code").touch()
            form = wait(pending, base)[0]
            assert [field["id"] for field in form["fields"]] == ["auth_input_1"]
            assert form["fields"][0]["required"]
            assert form["fields"][0]["label"] == "Mobile authenticator code"
            assert not (base / "mobile-code-submitted").exists()
            answer(form, {"auth_input_1": "246810"})
            wait(lambda: (base / "mobile-code-submitted").exists(), base)
            wait(lambda: not pending(), base)
            (base / "show-checkbox").touch()
            form = wait(pending, base)[0]
            assert [field["id"] for field in form["fields"]] == ["auth_choice_1", "auth_action"]
            choice = form["fields"][0]
            assert choice["label"] == "Remember this choice (currently unchecked)"
            assert choice["choices"] == ["Unchecked", "Checked"]
            assert choice["selected_index"] == 0
            assert not (base / "checkbox-changed").exists()
            answer(form, {"auth_choice_1": "Checked", "auth_action": action(form, "Continue")})
            wait(lambda: (base / "checkbox-changed").exists(), base)
            previous = form["challenge_id"]
            form = wait(
                lambda: next(
                    (form for form in pending() if form["challenge_id"] != previous), None
                ),
                base,
            )
            assert form["fields"][0]["selected_index"] == 1
            assert form["fields"][0]["label"] == "Remember this choice (currently checked)"
            assert not (base / "checkbox-confirmed").exists(), "button requires a fresh review"
            answer(form, {"auth_choice_1": "Checked", "auth_action": action(form, "Continue")})
            wait(lambda: (base / "checkbox-confirmed").exists(), base)
            wait(lambda: not pending(), base)
            (base / "show-recovery").touch()
            wait(lambda: (base / "settings-recovered").exists(), base)
            assert not pending(), "known settings reset must not require a form"
            assert any(row["stage"] == "recovering_settings" for row in stages())
            # A recurring recovery failure must go to review instead of looping silently.
            (base / "settings-recovered").unlink()
            (base / "show-recovery").touch()
            form = wait(pending, base)[0]
            assert "recovering them from the backup" in form["prompt"]
            assert not (base / "settings-recovered").exists()
            answer(
                form,
                {
                    "auth_choice_1": "5: Reset Default Settings",
                    "auth_choice_2": "Unchecked",
                    "auth_action": action(form, "No"),
                },
            )
            # Manual changes still require a fresh form before the No action.
            for _ in range(2):
                previous = form["challenge_id"]
                form = wait(
                    lambda previous=previous: next(
                        (item for item in pending() if item["challenge_id"] != previous), None
                    ),
                    base,
                )
                answer(
                    form,
                    {
                        "auth_choice_1": "5: Reset Default Settings",
                        "auth_choice_2": "Unchecked",
                        "auth_action": action(form, "No"),
                    },
                )
            wait(lambda: (base / "settings-recovered").exists(), base)
            wait(lambda: not pending(), base)
        else:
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
        if interactive:
            # An already-ready session must become unavailable for a new prompt and
            # explicitly restore readiness after the answer, without another launch.
            (base / "show-conflict").touch()
            form = wait(pending, base)[0]
            assert not gateway.process.ready
            future = client.portal.start_task_soon(gateway._connected_client)
            stack.callback(future.cancel)
            try:
                future.result(timeout=0.3)
            except TimeoutError:
                pass
            else:
                raise AssertionError("read bypassed a pending authentication prompt")
            answer(form, {"auth_action": action(form, "Yes")})
            # The TWS reconnect loop may replace its client while Gateway handles a modal.
            connected = future.result(timeout=30)
            assert gateway.process.ready and gateway.status().connected
        assert client.portal.call(gateway._connected_client) is connected
        if interactive:
            # A new sign-in can need recovery even when the Gateway process is reused.
            (base / "reauth").touch()
            form = wait(pending, base)[0]
            assert [field["id"] for field in form["fields"]] == ["username", "password"]
            answer(form, {"username": "test-user", "password": "test-gateway-password"})
            wait(lambda: (base / "submitted").exists(), base)
            (base / "settings-recovered").unlink()
        (base / "show-native-recovery").touch()
        wait(lambda: (base / "settings-recovered").exists() or (interactive and pending()), base)
        if interactive:
            assert not pending(), "Gateway recovery must not require review on the next login"
            (base / "accept-mfa").touch()
        # Check reuse within each ready session, since the modal can force a TWS reconnect.
        connected = client.portal.start_task_soon(gateway._connected_client).result(timeout=30)
        assert gateway.process.ready and gateway.status().connected
        logs = json.dumps(client.get("/v1/connections/ibkr/logs").json()["items"])
        assert "ibg.xml" not in logs and "ibg.Wed.xml" not in logs
        assert "test-gateway-password" not in logs and "test-user" not in logs
        assert "654321" not in logs and "sign out" not in logs
        assert "246810" not in logs
        assert "Remember this choice" not in logs
        if interactive:
            assert b"test-gateway-password" not in review.shown and b"test-user" not in review.shown
            audit = json.dumps(request({"method": "actions", "limit": 100}))
            assert "654321" not in audit and "test-gateway-password" not in audit
            assert "246810" not in audit
            assert "sign out" not in audit
            assert "Remember this choice" not in audit
            for private in (
                "Previous Gateway message",
                "security code expired",
                "Contact Customer Service",
            ):
                assert private not in audit and private not in logs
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
