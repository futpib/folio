"""On-demand Gateway supervisor in a separate systemd user service."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import signal
import socket
import stat
import struct
import sys
import time
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path

from ibkr_tws_http.config import Settings as IbkrSettings

from .broker import default_socket, trusted_path
from .config import Settings
from .credentials import credential_path
from .gateway import GatewayFailed, GatewayProcess
from .models import ConnectorError, LoginRequired
from .observability import emit
from .store import exclusive, private_directory


def same_user(writer):
    _, uid, _ = struct.unpack(
        "3i",
        writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12),
    )
    if uid != os.getuid():
        raise ValueError("unexpected Gateway supervisor owner")


class GatewayService:
    def __init__(self, settings, connection, tws, *, directory=None, env_file=None):
        self.settings, self.connection, self.tws = settings, connection, tws
        self.options = connection.gateway
        self.directory = directory or default_socket().parent / "folio-gateways"
        self.socket = self.directory / f"{tws.port}.sock"
        self.unit = f"folio-ibgateway-{tws.port}.service"
        self.env_file = env_file or credential_path()
        self.lock = asyncio.Lock()
        # Account mode, storage and credential routing must agree before reusing a
        # managed session. Folio-only settings and adapter code may change freely.
        self.profile = hashlib.sha256(
            json.dumps(
                {
                    "config": settings.config_path,
                    "state": settings.state_dir,
                    "connection": connection.id,
                    "gateway": asdict(self.options),
                    "host": tws.host,
                    "port": tws.port,
                    "credentials": self.env_file,
                    "broker": connection.credential_adapter,
                    "zond_socket": settings.zond_socket or default_socket(),
                },
                default=str,
                sort_keys=True,
            ).encode()
        ).hexdigest()

    def command(self):
        if self.settings.config_path is None:
            raise GatewayFailed("Managed IB Gateway requires a Folio configuration file.")
        return [
            sys.executable,
            "-m",
            "folio.gateway_service",
            "--config",
            str(self.settings.config_path),
            "--connection",
            self.connection.id,
            "--directory",
            str(self.directory),
            "--env-file",
            str(self.env_file),
        ]

    async def request(self, method):
        try:
            trusted_path(self.socket)
            meta = self.socket.lstat()
            if (
                not stat.S_ISSOCK(meta.st_mode)
                or meta.st_uid != os.getuid()
                or meta.st_mode & 0o077
            ):
                raise ValueError("Gateway endpoint must be an owner-only socket")
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(self.socket, limit=8192), 2
            )
        except (FileNotFoundError, ConnectionRefusedError):
            return None
        try:
            same_user(writer)
            writer.write(json.dumps({"method": method, "profile": self.profile}).encode() + b"\n")
            await asyncio.wait_for(writer.drain(), 2)
            line = await asyncio.wait_for(reader.readline(), 2)
            if not line.endswith(b"\n") or len(line) > 8192:
                raise ValueError("invalid Gateway supervisor response")
            result = json.loads(line)
            if not isinstance(result, dict) or type(result.get("ready")) is not bool:
                raise ValueError("invalid Gateway supervisor status")
            if result.get("profile") != self.profile:
                raise GatewayFailed(
                    f"IB Gateway configuration changed. Stop {self.unit}, then retry the read "
                    "to start a new session with the updated settings."
                )
            return result
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def start(self):
        emit("gateway_starting", mode=self.options.mode, unit=self.unit)
        runner = await asyncio.create_subprocess_exec(
            "/usr/bin/systemd-run",
            "--user",
            "--quiet",
            "--collect",
            "--expand-environment=no",
            "--service-type=exec",
            f"--unit={self.unit}",
            "--property=UMask=0077",
            "--property=KillMode=control-group",
            "--property=TimeoutStopSec=10",
            *(
                [f"--setenv=XDG_RUNTIME_DIR={os.environ['XDG_RUNTIME_DIR']}"]
                if "XDG_RUNTIME_DIR" in os.environ
                else []
            ),
            "--",
            *self.command(),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(runner.wait(), 10)
        finally:
            if runner.returncode is None:
                with suppress(ProcessLookupError):
                    runner.kill()
                await runner.wait()
        # A concurrent reader may have created the unit. Its private endpoint is
        # authoritative; never fall back to a child owned by folio.service.
        for _ in range(50):
            if result := await self.request("start"):
                return result
            await asyncio.sleep(0.1)
        raise GatewayFailed(
            f"Could not start {self.unit}. Check the systemd user manager and that unit's journal."
        )

    async def listening(self):
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(self.tws.host, self.tws.port), 1
            )
        except (OSError, TimeoutError):
            return False
        writer.close()
        await writer.wait_closed()
        return True

    async def ensure(self, connected):
        async with self.lock:
            try:
                status = await self.request("start")
                if status is None and not await self.listening():
                    status = await self.start()
                # Login belongs to the independent supervisor, never to a read's
                # connection lock. Only allow a short API reconnect once ready.
                deadline = time.monotonic() + min(self.tws.connect_timeout_seconds, 2)
                while True:
                    if status and status.get("error"):
                        error = status["error"]
                        if error["code"] == "login_required":
                            raise LoginRequired("IBKR is not authenticated. " + error["detail"])
                        raise GatewayFailed(error["detail"])
                    if status is not None and not status["ready"]:
                        raise LoginRequired(
                            "IBKR is not authenticated yet. Gateway startup and login continue "
                            "in the background. If prompted, complete sign-in through Zond on "
                            "the Folio machine or IBKR Mobile, then retry. "
                            f"Check progress with 'folio logs {self.connection.id}'."
                        )
                    if connected() and (status is None or status.get("ready")):
                        emit("gateway_connected", managed=status is not None)
                        return
                    if time.monotonic() >= deadline:
                        if status is not None:
                            raise GatewayFailed(
                                "IB Gateway is ready but its TWS API connection is unavailable; "
                                "retry after it reconnects."
                            )
                        raise LoginRequired(
                            "IBKR is not authenticated or its TWS API is unavailable. "
                            "Sign in to IB Gateway, enable its API, then retry."
                        )
                    await asyncio.sleep(0.1)
                    updated = await self.request("status")
                    if status is not None and updated is None:
                        raise GatewayFailed("IB Gateway supervisor exited; retry the read.")
                    status = updated
            except (OSError, ValueError, TimeoutError):
                raise GatewayFailed(
                    f"Could not contact {self.unit}. Check its journal and runtime directory."
                ) from None

    async def stop(self):
        # Folio owns only its TWS connection. Gateway and its credential pipe
        # remain in the separate service, including during a pending login.
        pass


class Supervisor:
    def __init__(self, service):
        self.service = service
        self.process = GatewayProcess(service.settings, service.connection, service.tws)
        self.process.lock_path = service.directory / f"{service.tws.port}.lock"
        self.startup = None
        self.error = None

    async def start(self):
        self.error = None
        try:
            await self.process.stop()
            await self.process.ensure(lambda: self.process.ready)
        except ConnectorError as error:
            self.error = {"code": error.code, "detail": str(error)}
        except (OSError, ValueError):
            self.error = {"code": "gateway_failed", "detail": "IB Gateway supervisor failed."}
            await self.process.stop()

    def status(self):
        process = self.process
        if self.startup is not None and not self.startup.done():
            return {"profile": self.service.profile, "ready": False, "error": None}
        error = self.error
        if process.failure is not None:
            error = {"code": process.failure.code, "detail": str(process.failure)}
        elif process.process is not None and process.process.returncode is not None:
            error = {"code": "gateway_failed", "detail": "IB Gateway exited; retry the read."}
        return {
            "profile": self.service.profile,
            "ready": process.ready and error is None,
            "error": error,
        }

    async def handle(self, reader, writer):
        try:
            same_user(writer)
            line = await asyncio.wait_for(reader.readline(), 2)
            if not line.endswith(b"\n") or len(line) > 8192:
                return
            request = json.loads(line)
            if not isinstance(request, dict) or request.get("method") not in {"start", "status"}:
                return
            state = self.status()
            if (
                request.get("profile") == self.service.profile
                and request["method"] == "start"
                and (self.startup is None or self.startup.done())
                and not state["ready"]
            ):
                self.startup = asyncio.create_task(self.start())
                # Only the read that starts a retry should see the previous failure.
                if error := state["error"]:
                    state["error"] = {
                        "code": error["code"],
                        "detail": (
                            f"The previous Gateway attempt failed. {error['detail']} "
                            "A new attempt has started in the background."
                        ),
                    }
            writer.write(json.dumps(state).encode() + b"\n")
            await asyncio.wait_for(writer.drain(), 2)
        except (OSError, ValueError, TimeoutError):
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def run(self):
        service = self.service
        private_directory(service.directory)
        trusted_path(service.directory)
        with exclusive(service.directory / f"{service.tws.port}.supervisor.lock"):
            service.socket.unlink(missing_ok=True)
            server = await asyncio.start_unix_server(self.handle, service.socket, limit=8192)
            service.socket.chmod(0o600)
            stopped = asyncio.Event()
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, stopped.set)
            try:
                async with server:
                    await stopped.wait()
            finally:
                if self.startup is not None:
                    self.startup.cancel()
                    await asyncio.gather(self.startup, return_exceptions=True)
                await self.process.stop()
                service.socket.unlink(missing_ok=True)


def main():
    from . import credentials

    parser = argparse.ArgumentParser(description="Independent Folio IB Gateway supervisor")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--connection", required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    credentials.DEFAULT_ENV_FILE = args.env_file
    settings = Settings.load(args.config)
    connection = settings.connection(args.connection)
    if connection.gateway is None:
        parser.error("connection has no managed Gateway")
    tws = IbkrSettings.load(connection.ibkr_config).tws
    service = GatewayService(
        settings, connection, tws, directory=args.directory, env_file=args.env_file
    )
    asyncio.run(Supervisor(service).run())


if __name__ == "__main__":
    main()
