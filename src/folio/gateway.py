"""IB Gateway process and login pipe, owned by its independent supervisor."""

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
from .observability import Recorder, current, emit
from .store import Store, private_directory

ORIGIN = "https://www.interactivebrokers.com"
ROOT = Path(__file__).resolve().parents[2]
AUTH_FIELDS = {"auth_action"} | {
    f"auth_{kind}_{index}" for kind in ("input", "choice") for index in range(1, 5)
}
STAGES = {
    "starting",
    "waiting_login_window",
    "reading_credentials",
    "waiting_credentials",
    "credentials_declined",
    "submitting_credentials",
    "login_not_submitted",
    "credentials_submitted",
    "credentials_rejected",
    "waiting_login_completion",
    "waiting_gateway_window",
    "opening_api_settings",
    "recovering_settings",
    "locating_api_controls",
    "api_controls_unavailable",
    "saving_api_settings",
    "verifying_api_settings",
    "api_settings_mismatch",
    "api_settings_error",
    "waiting_api_handshake",
    "ready",
    "login_timeout",
    "login_error",
    "waiting_auth_input",
    "submitting_auth_input",
    "auth_input_submitted",
    "auth_input_declined",
    "auth_input_not_submitted",
    "auth_prompt_changed",
    "unsupported_auth_prompt",
}
UI_STATES = {"unknown", "no_window", "login_form", "modal_dialog", "window"}
PROMPT_ISSUES = {
    "none",
    "multiple_dialogs",
    "unreadable_text",
    "editable_choice",
    "checkbox",
    "list",
    "tree",
    "table",
    "editable_multiline_input",
    "control_limit",
    "choice_limit",
    "text_limit",
}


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
        # Gateway outlives individual reads, so its login events use a connection log.
        self.recorder = Recorder(Store(settings.state_dir), connection)
        self.stage, self.ui = "starting", "unknown"
        self.prompt_issue = "none"

    def diagnostic(self, event, **fields):
        self.recorder.emit(
            event,
            stage=self.stage,
            ui=self.ui,
            prompt_issue=self.prompt_issue,
            mode=self.options.mode,
            api_port=self.tws.port,
            pid=self.process.pid if self.process else None,
            **fields,
        )

    def last_stage(self):
        issue = f" Prompt issue: {self.prompt_issue}." if self.prompt_issue != "none" else ""
        return (
            f"Last observed stage: {self.stage}; UI: {self.ui}; API port: {self.tws.port}.{issue}"
        )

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
            self.stage, self.ui = "starting", "unknown"
            self.prompt_issue = "none"
            self.diagnostic("gateway_login_stage")
            await self.send(
                type="ready", version=1, session_id=f"folio-{self.process.pid}", diagnostics=True
            )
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
                        self.diagnostic("gateway_exited", return_code=self.process.returncode)
                        raise GatewayFailed(
                            "IB Gateway exited before its API became ready. " + self.last_stage()
                        )
                    if time.monotonic() >= deadline:
                        self.diagnostic("gateway_startup_timeout", tws_connected=connected())
                        raise LoginRequired(
                            "IB Gateway did not become ready in time. "
                            + self.last_stage()
                            + " Check the Gateway login and settings, then retry."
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
        token = current.set(self.recorder)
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
                    if method == "diagnostic":
                        stage, ui = message.get("stage"), message.get("ui")
                        issue = message.get("prompt_issue", "none")
                        if (
                            stage not in STAGES
                            or ui not in UI_STATES
                            or not isinstance(issue, str)
                            or issue not in PROMPT_ISSUES
                            or (issue != "none" and stage != "unsupported_auth_prompt")
                        ):
                            raise ValueError("unexpected Gateway diagnostic")
                        if (stage, ui, issue) != (self.stage, self.ui, self.prompt_issue):
                            self.stage, self.ui, self.prompt_issue = stage, ui, issue
                            self.diagnostic("gateway_login_stage")
                    elif method == "status":
                        state = message.get("state")
                        if state not in {"starting", "working", "ready", "unavailable", "failed"}:
                            raise ValueError("unexpected Gateway state")
                        self.ready = state == "ready"
                        self.diagnostic("gateway_adapter_status", state=state)
                        if state == "failed":
                            self.failure = LoginRequired(
                                "IB Gateway sign-in failed. " + self.last_stage()
                            )
                        await self.send(type="recorded")
                    elif method == "challenge":
                        self.ready = False
                        if ident is not None:
                            raise ValueError("overlapping Gateway login")
                        if self.broker is None:
                            raise LoginRequired(
                                "IB Gateway needs interactive input. Enable credential_adapter "
                                "and run 'folio setup ibkr --yes' to answer through Zond. "
                                + self.last_stage()
                            )
                        fields = message.get("fields")
                        if (
                            not isinstance(fields, list)
                            or not fields
                            or len(fields) > 16
                            or any(
                                not isinstance(field, dict)
                                or field.get("id") not in {"username", "password"} | AUTH_FIELDS
                                for field in fields
                            )
                        ):
                            raise ValueError("unexpected Gateway credential fields")
                        dialog = any(field["id"] in AUTH_FIELDS for field in fields)
                        prompt = (
                            message.get("prompt")
                            if dialog
                            else (
                                f"Sign in to IB Gateway ({self.options.mode}). "
                                "Approve IBKR Mobile authentication when prompted."
                            )
                        )
                        if not dialog and message.get("retry_credentials") is True:
                            reason = message.get("retry_reason", "credentials_rejected")
                            detail = message.get("retry_message", "")
                            if reason not in {
                                "",
                                "credentials_rejected",
                                "authentication_incomplete",
                            }:
                                raise ValueError("invalid Gateway retry reason")
                            if not isinstance(detail, str) or len(detail.encode()) > 2500:
                                raise ValueError("invalid Gateway retry message")
                            retry = {
                                "credentials_rejected": (
                                    "IBKR rejected the username or password. Check the username "
                                    "and Caps Lock; passwords are case sensitive. "
                                ),
                                "authentication_incomplete": (
                                    "The previous sign-in did not complete and Gateway returned "
                                    "to login. Resolve the Gateway message below before retrying. "
                                ),
                                "": "",
                            }[reason]
                            prompt = (
                                retry
                                + "Enter credentials to try again, or reject this form to stop. "
                                "Previously used credentials will not be sent automatically. "
                                "Answers are not saved to .env.local.\n\n"
                                + prompt
                                + ("\n\nPrevious Gateway message:\n" + detail if detail else "")
                            )
                        if not isinstance(prompt, str) or len(prompt.encode()) > 4096:
                            raise ValueError("invalid Gateway prompt")
                        if dialog and any(field["id"] not in AUTH_FIELDS for field in fields):
                            raise ValueError("mixed Gateway authentication fields")
                        self.diagnostic(
                            "gateway_form_requested", form="dialog" if dialog else "credentials"
                        )
                        ident = await self.broker.challenge(
                            "IB Gateway",
                            fields,
                            ORIGIN,
                            prompt=prompt,
                            context={
                                "application": "IB Gateway",
                                "mode": self.options.mode,
                                "api_port": self.tws.port,
                                "read_only_api": True,
                                "step": "gateway_dialog" if dialog else "credentials",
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
            self.diagnostic("gateway_login_failed", reason="credentials_unavailable")
        except (OSError, ValueError, TypeError, AttributeError, TimeoutError):
            self.diagnostic("gateway_login_failed", reason="launcher_protocol_closed_or_invalid")
            self.failure = GatewayFailed(
                "IB Gateway launcher failed. "
                + self.last_stage()
                + " Check ib-tws, Java, Xvfb and Gateway settings."
            )
        finally:
            self.ready = False
            for task in (line, answer):
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            if self.broker is not None:
                self.broker.close()
            current.reset(token)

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
