"""Isolated Gateway login pipe and TWS TCP peer for Folio process lifecycle tests."""

from __future__ import annotations

import json
import os
import socketserver
import struct
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path


def send(**body):
    print(json.dumps(body), flush=True)


def receive():
    return json.loads(sys.stdin.readline())


def exact(client, size):
    result = b""
    while len(result) < size:
        part = client.recv(size - len(result))
        if not part:
            raise EOFError
        result += part
    return result


def message(client):
    return exact(client, struct.unpack("!I", exact(client, 4))[0]).split(b"\0")


def frame(*fields):
    data = ("\0".join(map(str, fields)) + "\0").encode()
    return struct.pack("!I", len(data)) + data


class Peer(socketserver.BaseRequestHandler):
    def handle(self):
        client = self.request
        try:
            if exact(client, 4) != b"API\0":
                return
            message(client)
            client.sendall(frame(178, "20261127 00:00:00 UTC"))
            assert message(client)[0] == b"71"
            client.sendall(frame(9, 1, 100) + frame(15, 1, "DU424242"))
            while True:
                request = message(client)
                if request[0] == b"61":
                    client.sendall(frame(62, 1))
                elif request[0] == b"62":
                    client.sendall(
                        frame(63, 1, request[2].decode(), "DU424242", "NetLiquidation", 1000, "USD")
                        + frame(64, 1, request[2].decode())
                    )
        except (OSError, EOFError):
            pass


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def gateway(port, directory, env_file):
    from folio.credentials import read_credentials

    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "launches").open("a") as stream:
        stream.write(str(os.getpid()) + "\n")
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    (directory / "child").write_text(str(child.pid))
    greeting = receive()
    assert greeting["type"] == "ready"
    if (directory / "crash").exists():
        return
    values = read_credentials("ibkr", env_file)
    missing = [name for name in ("username", "password") if name not in values]
    ident = None
    if missing:
        send(
            method="challenge",
            fields=[
                {"id": name, "label": name, "kind": "secret" if name == "password" else "text"}
                for name in missing
            ],
        )
        ident = receive()["challenge_id"]
        if (directory / "withdraw").exists():
            send(method="withdraw", challenge_id=ident)
            assert receive()["values"] is None
            assert receive()["type"] == "recorded"
            (directory / "withdrawn").touch()
            time.sleep(600)
        reply = receive()
        if reply.get("values") is None:
            time.sleep(600)
        values.update(reply["values"])
    assert values == {"username": "fixture-user", "password": "fixture-password"}
    values.clear()
    if (directory / "auth_followup").exists():
        if ident is not None:
            send(method="result", challenge_id=ident, outcome="succeeded")
            assert receive()["type"] == "recorded"
        send(method="diagnostic", stage="waiting_auth_input", ui="modal_dialog")
        send(
            method="challenge",
            prompt="Fixture Gateway asks for a device code.",
            fields=[
                {"id": "auth_input_1", "label": "Device code", "kind": "secret"},
                {"id": "auth_action", "label": "Action", "kind": "choice", "choices": ["Submit"]},
            ],
        )
        ident = receive()["challenge_id"]
        reply = receive()
        if reply.get("values") is None:
            time.sleep(600)
        assert reply["values"] == {"auth_input_1": "fixture-code", "auth_action": "Submit"}
        reply["values"].clear()
        (directory / "auth_answered").touch()
    send(method="status", state="working")
    assert receive()["type"] == "recorded"
    unsupported = directory / "unsupported_prompt"
    if unsupported.exists():
        for _ in range(2):
            send(
                method="diagnostic",
                stage="unsupported_auth_prompt",
                ui="modal_dialog",
                prompt_issue=unsupported.read_text(),
                text="fixture-password",
            )
        send(method="status", state="failed")
        assert receive()["type"] == "recorded"
        time.sleep(600)
    if greeting.get("diagnostics"):
        for _ in range(2):
            send(
                method="diagnostic",
                stage="fixture-password"
                if (directory / "bad_diagnostic").exists()
                else "unsupported_auth_prompt"
                if (directory / "bad_prompt_issue").exists()
                else "waiting_login_completion",
                ui="modal_dialog",
                **(
                    {"prompt_issue": "fixture-password"}
                    if (directory / "bad_prompt_issue").exists()
                    else {}
                ),
                text="fixture-password",
            )
    (directory / "submitted").touch()
    while (directory / "hold").exists():
        time.sleep(0.05)
    with Server(("127.0.0.1", port), Peer) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        while (directory / "hold_ready").exists():
            time.sleep(0.05)
        if ident is not None:
            send(method="result", challenge_id=ident, outcome="succeeded")
            assert receive()["type"] == "recorded"
        send(method="status", state="ready")
        assert receive()["type"] == "recorded"
        while sys.stdin.readline():
            pass
        server.shutdown()
    child.terminate()
    child.wait()


def command(self):
    from folio.credentials import credential_path

    return [
        sys.executable,
        __file__,
        "--gateway",
        str(self.tws.port),
        str(self.options.settings_dir),
        str(credential_path()),
    ]


if __name__ == "__main__":
    if sys.argv[1] == "--gateway":
        with suppress(BrokenPipeError):
            gateway(int(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4]))
    elif sys.argv[1] == "--supervisor":
        from folio.gateway import GatewayProcess
        from folio.gateway_service import main

        GatewayProcess.command = command
        sys.argv.pop(1)
        main()
    else:
        from folio import credentials, ibkr
        from folio.cli import daemon
        from folio.gateway import GatewayProcess
        from folio.gateway_service import GatewayService

        credentials.DEFAULT_ENV_FILE = Path.cwd() / ".env.local"
        GatewayProcess.command = command
        if sys.argv[1] == "--persistent-daemon":
            original = GatewayService.command

            def supervisor_command(self):
                return [sys.executable, __file__, "--supervisor", *original(self)[3:]]

            GatewayService.command = supervisor_command
            sys.argv.pop(1)
        else:
            ibkr.GatewayService = GatewayProcess
        daemon()
