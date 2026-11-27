#!/usr/bin/env python3
"""Run IB Gateway with a private zond protocol and an invisible display."""

import argparse
import fcntl
import os
import subprocess
import sys
from pathlib import Path

ADAPTER = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway-home", type=Path, default=Path("/usr/share/ib-tws"))
    parser.add_argument("--settings-dir", type=Path, required=True)
    parser.add_argument("--mode", choices=["paper", "live"], required=True)
    parser.add_argument("--api-port", type=int, required=True)
    parser.add_argument(
        "--env-file",
        type=Path,
        default=ADAPTER.parents[1] / ".env.local",
        help="local credentials file (default: this checkout's .env.local)",
    )
    parser.add_argument(
        "--agent-jar",
        type=Path,
        help="use a prebuilt agent instead of building this checkout's adapter at startup",
    )
    args = parser.parse_args()
    if os.environ.get("ZOND_ADAPTER_PROTOCOL") != "1":
        parser.error("configure this executable as a zondd credential adapter")
    if not 1 <= args.api_port <= 65535 or not args.settings_dir.is_absolute():
        parser.error("an absolute settings directory and valid API port are required")
    args.gateway_home = args.gateway_home.expanduser().resolve()
    java = args.gateway_home / "jre/bin/java"
    if not java.is_file():
        parser.error("install IB Gateway first")
    args.settings_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = os.open(
        args.settings_dir / ".folio-gateway.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
    )
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock)
        parser.error("another launcher owns this Gateway settings directory")
    os.set_inheritable(lock, True)
    try:
        run_gateway(args, parser)
    finally:
        os.close(lock)


def run_gateway(args, parser):
    java = args.gateway_home / "jre/bin/java"
    if args.agent_jar is None:
        try:
            # Stdout and stdin belong to the private zond protocol, not build tools.
            subprocess.run(
                [str(ADAPTER / "build.sh"), str(args.gateway_home)],
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=sys.stderr,
            )
        except (OSError, subprocess.CalledProcessError) as error:
            parser.error(f"could not build the Gateway adapter: {error}")
        args.agent_jar = ADAPTER / "build/zond-ibgateway.jar"
    if not args.agent_jar.is_file():
        parser.error(f"Gateway adapter JAR does not exist: {args.agent_jar}")
    command = [
        "/usr/bin/xvfb-run",
        "-a",
        "-e",
        "/dev/null",
        "-s",
        "-screen 0 1280x800x24 -nolisten tcp",
        str(java),
        "-Xmx768m",
        "-Duser.language=en",
        "-Duser.country=US",
        f"-Dfolio.gateway.settings={args.settings_dir.resolve()}",
        f"-Dfolio.credentials.python={sys.executable}",
        f"-Dfolio.credentials.reader={ADAPTER.parents[1] / 'src/folio/credentials.py'}",
        f"-Dfolio.credentials.file={args.env_file.expanduser().resolve()}",
        f"-javaagent:{args.agent_jar.resolve()}={args.mode}:{args.api_port}",
        "-cp",
        str(args.gateway_home / "jars/*"),
    ]
    for module in [
        "java.base/java.util",
        "java.base/java.util.concurrent",
        "java.desktop/java.awt",
        "java.desktop/java.awt.dnd",
        "java.desktop/javax.swing",
        "java.desktop/javax.swing.event",
        "java.desktop/javax.swing.plaf.basic",
        "java.desktop/javax.swing.table",
        "java.desktop/sun.awt",
        "java.desktop/sun.swing",
        "jdk.management/com.sun.management.internal",
    ]:
        command.append(f"--add-opens={module}=ALL-UNNAMED")
    command += [
        "--add-exports=java.base/sun.util=ALL-UNNAMED",
        "--add-exports=java.desktop/sun.awt.X11=ALL-UNNAMED",
        "ibgateway.GWClient",
        str(args.settings_dir),
    ]
    os.chdir(args.gateway_home / "jars")
    os.execv(command[0], command)


if __name__ == "__main__":
    main()
