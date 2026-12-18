from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path

import pytest

from folio.config import Settings

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("folio_setup", ROOT / "scripts/setup-folio.py")
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


def test_setup_preserves_ibkr_policy_and_registers_scoped_recipients(tmp_path):
    legacy = tmp_path / "ibkr-tws-http/config.toml"
    legacy.parent.mkdir()
    original = "[server]\nport=9812\n[tws]\nclient_id=82\n"
    legacy.write_text(original)
    source = setup.config_source(tmp_path, zond=True, chromium="/usr/bin/true", port=None)
    parsed = tomllib.loads(source)
    parsed["storage"] = {"path": str(tmp_path / "state")}
    assert parsed["server"]["port"] == 9812
    assert parsed["connections"]["ibkr"]["ibkr_config"] == str(legacy)
    assert legacy.read_text() == original
    config = tmp_path / "folio/config.toml"
    settings = Settings.from_data(parsed, config)
    zond = '[principals.test]\npolicy="ask"\n'
    result = setup.recipient_config(zond, config, parsed["connections"], settings)
    assert result.startswith(zond)
    recipients = tomllib.loads(result)["credential_recipients"]
    assert set(recipients) == {"folio-bog", "folio-wolt"}
    assert recipients["folio-bog"]["field_ids"] == ["otp", "password", "username"]
    assert "program" not in recipients["folio-bog"]
    assert setup.recipient_config(result, config, parsed["connections"], settings) == result
    with pytest.raises(ValueError, match="custom"):
        setup.recipient_config(
            result.replace("Folio bog", "Custom bank"), config, parsed["connections"], settings
        )
    unit = setup.render_unit(config)
    assert "UMask=0077" in unit and "Restart=on-failure" in unit
    assert "zondd.service" not in unit and str(config) in unit


def test_missing_chromium_keeps_default_toml_valid(tmp_path):
    source = setup.config_source(tmp_path, zond=True, chromium=None, port=None)
    assert "browser" not in tomllib.loads(source)


def test_unavailable_dependencies_leave_old_cli_in_place(tmp_path, monkeypatch):
    import re
    import shutil
    import subprocess
    import sys

    if not shutil.which("uv"):
        pytest.skip("requires uv")
    for name in ("pyproject.toml", "uv.lock", "README.md"):
        shutil.copy(ROOT / name, tmp_path)
    monkeypatch.setattr(setup, "ROOT", tmp_path)
    monkeypatch.setenv("UV_PYTHON", sys.executable)
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "empty-cache"))
    subprocess.run(["uv", "venv", ".venv"], cwd=tmp_path, check=True)
    venv = tmp_path / ".venv"
    cli = venv / "bin/folio"
    cli.write_text("existing cli")
    # Simulate a Python upgrade that makes uv replace the environment before downloading.
    config = venv / "pyvenv.cfg"
    config.write_text(
        re.sub(r"(?m)^version_info = .*", "version_info = 3.10.0", config.read_text())
    )
    with pytest.raises(subprocess.CalledProcessError):
        setup.sync_environment()
    assert cli.read_text() == "existing cli"
    assert "3.10.0" in config.read_text()


def test_setup_preserves_a_concurrent_service_unit_edit(tmp_path, monkeypatch):
    import json
    import subprocess
    import sys

    config = tmp_path / "folio/config.toml"
    config.parent.mkdir()
    original = (
        f'[browser]\nexecutable={json.dumps(sys.executable)}\n[connections.wolt]\nprovider="wolt"\n'
    )
    config.write_text(original)
    unit = tmp_path / "systemd/user/folio.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(setup.MARKER + "\n[Service]\nExecStart=/usr/bin/true\n")
    changed = "# edited by user during setup\n[Service]\nExecStart=/usr/bin/false\n"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(setup.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(setup.os, "getuid", lambda: 1000)
    monkeypatch.setattr(setup.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1))

    def run(*command, **kwargs):
        if command[0] == "uv":
            unit.write_text(changed)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(setup.legacy, "run", run)
    with pytest.raises(ValueError, match="unit changed"):
        setup.main(["--no-linger"])
    assert unit.read_text() == changed
    assert config.read_text() == original


@pytest.mark.parametrize("original_policy", [None, ""])
def test_setup_preserves_policy_created_during_default_registration(
    tmp_path, monkeypatch, original_policy
):
    import subprocess

    config = tmp_path / "folio/config.toml"
    config.parent.mkdir()
    original = '[connections.wolt]\nprovider="wolt"\ncredential_adapter=false\n'
    config.write_text(original)
    zond = tmp_path / "zondd/config.toml"
    zond.parent.mkdir()
    if original_policy is not None:
        zond.write_text(original_policy)
    changed = "# saved by administrator during setup\n[approvals]\nenabled=false\n"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(setup.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(setup.os, "getuid", lambda: 1000)
    monkeypatch.setattr(setup.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1))

    def run(*command, **kwargs):
        if command[0] == "uv":
            zond.write_text(changed)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(setup.legacy, "run", run)
    with pytest.raises(ValueError, match="zond configuration changed"):
        setup.main(["--zond", "--no-linger"])
    assert zond.read_text() == changed
    assert config.read_text() == original
