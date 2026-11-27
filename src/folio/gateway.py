"""On-demand IB Gateway process and its private login pipe, owned by Folio."""

from __future__ import annotations

import asyncio
import contextvars
import fcntl
import json
import os
import signal
import sys
import time
from contextlib import suppress
from pathlib import Path

from ibkr_tws_http.official import OfficialGateway

from .broker import ServiceBroker, default_socket
from .credentials import credential_path
from .models import ConnectorError, LoginRequired
from .observability import emit
from .store import private_directory

ORIGIN = "https://www.interactivebrokers.com"
ROOT = Path(__file__).resolve().parents[2]


class GatewayFailed(ConnectorError):
    code = "gateway_failed"


class GatewayProcess:
    def __init__(self, settings, connection, tws):
        self.options = connection.gateway
        self.tws = tws
        self.broker = ServiceBroker(settings, connection) if connection.credential_adapter else None
        self.lock_path = default_socket().parent / "folio-gateways" / f"{tws.port}.lock"
        self.lock_fd = None
        self.lock = asyncio.Lock()
        self.process = None
        self.protocol = None
        self.failure = None
        self.ready = False

    def command(self):
        return [
            sys.executable,
            str(ROOT / "adapters/ibgateway/launch.py"),
            "--gateway-home",
            str(self.options.home),
            "--settings-dir",
            str(self.options.settings_dir),
            "--mode",
            self.options.mode,
            "--api-port",
            str(self.tws.port),
            "--env-file",
            str(credential_path()),
        ]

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

    async def launch(self):
        private_directory(self.lock_path.parent)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return
        except BaseException:
            os.close(fd)
            raise
        self.lock_fd = fd
        try:
            if await self.listening():
                os.close(self.lock_fd)
                self.lock_fd = None
                return
            emit("gateway_starting", mode=self.options.mode)
            spawning = asyncio.create_task(
                asyncio.create_subprocess_exec(
                    *self.command(),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env={**os.environ, "ZOND_ADAPTER_PROTOCOL": "1"},
                    start_new_session=True,
                    limit=65536,
                )
            )
            try:
                self.process = await asyncio.shield(spawning)
            except asyncio.CancelledError:
                self.process = await spawning
                raise
            self.failure = None
            self.ready = False
            await self.send(type="ready", version=1, session_id=f"folio-{self.process.pid}")
            self.protocol = asyncio.create_task(self.relay(), context=contextvars.Context())
        except BaseException:
            await self.stop()
            raise

    async def ensure(self, connected):
        async with self.lock:
            if connected() and (self.process is None or self.ready) and self.failure is None:
                return
            if self.process is not None and self.process.returncode is not None:
                await self.stop()
            deadline = time.monotonic() + self.options.startup_timeout_seconds
            try:
                while not (connected() and (self.process is None or self.ready)):
                    if self.failure is not None:
                        raise self.failure
                    if self.process is not None and self.process.returncode is not None:
                        raise GatewayFailed("IB Gateway exited before its API became ready.")
                    if time.monotonic() >= deadline:
                        raise LoginRequired(
                            "IB Gateway did not become ready in time. Complete IBKR Mobile "
                            "approval if requested, check the Gateway settings, then retry."
                        )
                    # A managed Gateway must verify its API settings as well as complete
                    # the TWS handshake; an open socket only prevents a duplicate launch.
                    if self.process is None and not await self.listening():
                        await self.launch()
                    await asyncio.sleep(0.1)
                emit("gateway_connected", managed=self.process is not None)
            except (OSError, ValueError):
                await self.stop()
                raise GatewayFailed(
                    "Could not launch IB Gateway. Check ib-tws, Java, Xvfb and Gateway paths."
                ) from None
            except BaseException:
                await self.stop()
                raise

    async def send(self, **message):
        frame = (json.dumps(message) + "\n").encode()
        if len(frame) > 128 * 1024:
            raise ValueError("oversize Gateway reply")
        self.process.stdin.write(frame)
        await asyncio.wait_for(self.process.stdin.drain(), 5)

    async def relay(self):
        line = asyncio.create_task(self.process.stdout.readline())
        answer = None
        ident = None
        delivered = False
        try:
            while True:
                done, _ = await asyncio.wait(
                    {line, answer} if answer else {line}, return_when=asyncio.FIRST_COMPLETED
                )
                if line in done:
                    raw = line.result()
                    if not raw.endswith(b"\n") or len(raw) > 65536:
                        raise ValueError("Gateway pipe closed or frame too large")
                    message = json.loads(raw)
                    method = message.get("method")
                    if method == "status":
                        self.ready = message.get("state") == "ready"
                        if message.get("state") == "failed":
                            self.failure = LoginRequired(
                                "IB Gateway sign-in failed; retry the read."
                            )
                        await self.send(type="recorded")
                    elif method == "challenge":
                        self.ready = False
                        if ident is not None:
                            raise ValueError("overlapping Gateway login")
                        if self.broker is None:
                            raise LoginRequired(
                                "IB Gateway needs credentials. Run 'folio credentials ibkr' "
                                "or enable credential_adapter and run 'folio setup --yes'."
                            )
                        fields = message.get("fields")
                        if (
                            not isinstance(fields, list)
                            or not fields
                            or any(
                                not isinstance(field, dict)
                                or field.get("id") not in {"username", "password"}
                                for field in fields
                            )
                        ):
                            raise ValueError("unexpected Gateway credential fields")
                        ident = await self.broker.challenge(
                            "IB Gateway",
                            fields,
                            ORIGIN,
                            prompt=f"Sign in to IB Gateway ({self.options.mode}). "
                            "Approve IBKR Mobile authentication when prompted.",
                            context={
                                "application": "IB Gateway",
                                "mode": self.options.mode,
                                "api_port": self.tws.port,
                                "read_only_api": True,
                            },
                        )
                        delivered = False
                        await self.send(type="opened", challenge_id=ident)
                        answer = asyncio.create_task(self.broker.receive())
                    elif method == "withdraw" and ident == message.get("challenge_id"):
                        if answer is not None:
                            if answer.done():
                                reply = answer.result()
                                delivered = isinstance(reply.get("values"), dict)
                                if delivered:
                                    reply["values"].clear()
                            else:
                                answer.cancel()
                                await asyncio.gather(answer, return_exceptions=True)
                            answer = None
                        if delivered:
                            await self.broker.result(ident, "cancelled")
                        else:
                            await self.broker.withdraw(ident)
                        await self.send(
                            type="answered", challenge_id=ident, status="withdrawn", values=None
                        )
                        await self.send(type="recorded")
                        ident = None
                    elif method == "result" and ident == message.get("challenge_id"):
                        if message.get("outcome") not in {"succeeded", "failed", "cancelled"}:
                            raise ValueError("unexpected Gateway login outcome")
                        await self.broker.result(ident, message["outcome"])
                        await self.send(type="recorded")
                        ident = None
                    else:
                        raise ValueError("unexpected Gateway message")
                    line = asyncio.create_task(self.process.stdout.readline())
                if answer is not None and answer in done:
                    reply = answer.result()
                    answer = None
                    try:
                        await self.send(**reply)
                        delivered = isinstance(reply.get("values"), dict)
                        if not delivered:
                            self.failure = LoginRequired(
                                "IB Gateway sign-in was declined or expired; retry when ready."
                            )
                    finally:
                        values = reply.pop("values", None)
                        if isinstance(values, dict):
                            values.clear()
        except LoginRequired as error:
            self.failure = error
        except (OSError, ValueError, TypeError, AttributeError, TimeoutError):
            self.failure = GatewayFailed(
                "IB Gateway launcher failed. Check ib-tws, Java, Xvfb and Gateway settings."
            )
        finally:
            self.ready = False
            for task in (line, answer):
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            if self.broker is not None:
                self.broker.close()

    async def stop(self):
        if self.protocol is not None:
            self.protocol.cancel()
            await asyncio.gather(self.protocol, return_exceptions=True)
            self.protocol = None
        if self.broker is not None:
            self.broker.close()
        if self.process is not None:
            process, self.process = self.process, None
            if process.stdin is not None:
                process.stdin.close()
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(process.wait(), 5)
            except TimeoutError:
                pass
            finally:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None
        self.failure = None
        self.ready = False


class OnDemandGateway(OfficialGateway):
    def __init__(self, tws, process):
        super().__init__(tws)
        self.process = process

    async def _connected_client(self):
        await self.process.ensure(lambda: self.status().connected)
        return await super()._connected_client()

    async def stop(self):
        try:
            await super().stop()
        finally:
            await self.process.stop()
