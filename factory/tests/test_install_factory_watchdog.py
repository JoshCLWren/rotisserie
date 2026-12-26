"""The watchdog installer writes a service that systemd can start."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

INSTALLER = Path(__file__).resolve().parents[1] / "scripts" / "install-factory-watchdog.sh"
STORE = ("FACTORY_TURSO_URL", "FACTORY_TURSO_TOKEN_FILE", "FACTORY_STATE_SQLITE")


@pytest.mark.parametrize("url", [None, "http://127.0.0.1:18090"])
def test_the_service_names_its_store_and_its_command(tmp_path: Path, url: str | None) -> None:
    tools = tmp_path / "bin"
    tools.mkdir()
    systemctl = tools / "systemctl"
    systemctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    systemctl.chmod(0o755)
    env = {name: value for name, value in os.environ.items() if name not in STORE}
    env |= {"PATH": f"{tools}:{env['PATH']}", "XDG_CONFIG_HOME": str(tmp_path / "config")}
    if url is not None:
        env["FACTORY_TURSO_URL"] = url
    done = subprocess.run(
        ["bash", str(INSTALLER), str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    unit = tmp_path / "config/systemd/user/rotisserie-factory-watchdog.service"
    lines = unit.read_text(encoding="utf-8").splitlines()
    assert sum(line.startswith("ExecStart=") for line in lines) == 1
    assert (f'Environment="FACTORY_TURSO_URL={url}"' in lines) == (url is not None)
