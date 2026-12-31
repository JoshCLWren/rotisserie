"""The services that keep baste current."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

INSTALL = Path(__file__).resolve().parents[1] / "install"
GIT = ("git", "-c", "user.email=t@example.com", "-c", "user.name=t")


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run([*GIT, "-C", str(repo), *args], check=True, text=True, capture_output=True)
    return done.stdout.strip()


def _stub(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


class Computer:
    """A checkout with a remote, one adopter, and fake uv and gh commands."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.interval = "0"
        self.refresh_interval = "0"
        self.calls = tmp / "calls"
        self.calls.touch()
        source = tmp / "source"
        scripts = source / "factory/install"
        scripts.mkdir(parents=True)
        for name in ("update-baste.sh",):
            shutil.copy(INSTALL / name, scripts / name)
        _stub(scripts / "overlay.sh", f'echo "overlay $1" >>"{self.calls}"; [ ! -e "{tmp}/overlay-fails" ]')
        _git(source, "init", "-qb", "main")
        _git(source, "add", "-A")
        _git(source, "commit", "-qm", "one")
        self.source = source
        self.checkout = tmp / "checkout"
        subprocess.run([*GIT, "clone", "-q", str(source), str(self.checkout)], check=True)
        self.adopter = tmp / "adopter"
        self.bin = tmp / "bin"
        self.built = tmp / "built"
        version = f'echo "built from $(cat "{self.built}") on main, clean, 1m ago"'
        _stub(self.bin / "baste", version)
        _stub(self.bin / "python", "exec python3 \"$@\"")
        _stub(self.adopter / ".venv/bin/baste", version)
        _stub(
            self.bin / "uv",
            f'[ "$*" = "tool dir --bin" ] && {{ echo "{self.bin}"; exit; }}\necho "uv $*" >>"{self.calls}"',
        )
        self.install(_git(source, "rev-parse", "HEAD"))

        _git(self.adopter, "init", "-q")
        (self.adopter / ".git/rotisserie-overlay").write_text(_git(source, "rev-parse", "HEAD") + "\n", encoding="utf-8")

    def install(self, commit: str) -> None:
        self.built.write_text(commit[:7], encoding="utf-8")

    def merge(self) -> None:
        _git(self.source, "commit", "-q", "--allow-empty", "-m", "two")

    def env(self) -> dict[str, str]:
        return {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "XDG_RUNTIME_DIR": str(self.tmp),
            "BOARD_LIVE_INTERVAL": self.interval,
            "BOARD_LIVE_REFRESH_INTERVAL": self.refresh_interval,
        }

    def update(self) -> subprocess.CompletedProcess[str]:
        script = self.checkout / "factory/install/update-baste.sh"
        return subprocess.run(
            [str(script), str(self.adopter)], text=True, capture_output=True, env=self.env(), check=False
        )

    def called(self) -> list[str]:
        return self.calls.read_text(encoding="utf-8").splitlines()


@pytest.fixture
def computer(tmp_path: Path) -> Computer:
    home = tmp_path / "a folder with spaces"
    home.mkdir()
    return Computer(home)


def test_a_current_install_is_left_alone(computer: Computer) -> None:
    assert computer.update().returncode == 0
    assert computer.called() == []


def test_a_merge_updates_both_installs_and_the_overlay(computer: Computer) -> None:
    computer.merge()
    done = computer.update()
    assert done.returncode == 0, done.stderr
    tool, overlay = computer.called()
    assert tool.startswith("uv tool install")
    assert overlay == f"overlay {computer.adopter}"
    merged = _git(computer.source, "rev-parse", "HEAD")
    assert _git(computer.checkout, "rev-parse", "HEAD") == merged


def test_an_overlay_that_failed_runs_again(computer: Computer) -> None:
    computer.merge()
    fails = computer.tmp / "overlay-fails"
    fails.touch()
    assert computer.update().returncode != 0
    computer.install(_git(computer.source, "rev-parse", "HEAD"))
    fails.unlink()
    computer.calls.write_text("", encoding="utf-8")
    assert computer.update().returncode == 0
    assert f"overlay {computer.adopter}" in computer.called()
    computer.calls.write_text("", encoding="utf-8")
    assert computer.update().returncode == 0
    assert computer.called() == []


def test_a_local_commit_outside_main_is_discarded_for_latest_main(computer: Computer) -> None:
    _git(computer.checkout, "commit", "-q", "--allow-empty", "-m", "mine")
    done = computer.update()
    assert done.returncode == 0, done.stderr
    assert _git(computer.checkout, "rev-parse", "HEAD") == _git(computer.source, "rev-parse", "HEAD")
    assert _git(computer.checkout, "branch", "--show-current") == "main"


@pytest.mark.parametrize("problem", ["edited", "branch"])
def test_a_checkout_in_use_converges_to_latest_main(computer: Computer, problem: str) -> None:
    computer.merge()
    script = computer.checkout / "factory/install/update-baste.sh"
    if problem == "edited":
        script.write_text(script.read_text(encoding="utf-8") + "# mine\n", encoding="utf-8")
    else:
        _git(computer.checkout, "switch", "-qc", "mine")
    merged = _git(computer.source, "rev-parse", "HEAD")
    done = computer.update()
    assert done.returncode == 0, done.stderr
    assert _git(computer.checkout, "branch", "--show-current") == "main"
    assert _git(computer.checkout, "rev-parse", "HEAD") == merged
    assert any(call.startswith("uv tool install") for call in computer.called())


def test_services_name_the_checkout(computer: Computer) -> None:
    _stub(computer.bin / "systemctl", f'echo "systemctl $*" >>"{computer.calls}"')
    _stub(computer.bin / "loginctl", f'echo "loginctl $1" >>"{computer.calls}"; echo no')
    env = {
        **computer.env(),
        "XDG_CONFIG_HOME": str(computer.tmp / "config"),
        "FACTORY_TURSO_URL": "https://store.example/a%20b",
        "FACTORY_TURSO_TOKEN_FILE": "/keys/store",
        "FACTORY_TURSO_TOKEN": "never-copied",
    }
    env.pop("FACTORY_STATE_SQLITE", None)
    units = computer.tmp / "config/systemd/user"
    units.mkdir(parents=True)
    (units / "rotisserie-board-live.service").write_text("[Service]\n", encoding="utf-8")
    subprocess.run([str(INSTALL / "services.sh"), str(computer.adopter)], env=env, check=True)
    repair = (units / "rotisserie-labels.service").read_text(encoding="utf-8")
    assert (
        "ExecStart=flock -w 300 %t/rotisserie-baste.lock"
        f' "{computer.bin}/baste" labels --repair' in repair
    )
    assert not (units / "rotisserie-board-live.service").exists()
    assert "systemctl --user disable --now rotisserie-board-live.service" in computer.called()
    assert "loginctl enable-linger" in computer.called()
    timer = (units / "rotisserie-update.timer").read_text(encoding="utf-8")
    assert "OnUnitInactiveSec=2min" in timer
    assert "WantedBy=timers.target" in timer
    update = (units / "rotisserie-update.service").read_text(encoding="utf-8")
    assert f'ExecStart="{INSTALL}/update-baste.sh" "{computer.adopter}"' in update
    re_age = (units / "rotisserie-re-age.service").read_text(encoding="utf-8")
    assert f'ExecStart="{computer.bin}/baste" re-age --stale' in re_age
    assert f"WorkingDirectory={computer.adopter}\n" in re_age
    for name, directory in (
        ("rotisserie-re-age", computer.adopter),
        ("rotisserie-re-age-self", INSTALL.parents[1]),
    ):
        assert "OnUnitInactiveSec=1h" in (units / f"{name}.timer").read_text(encoding="utf-8")
        service = (units / f"{name}.service").read_text(encoding="utf-8")
        assert f"WorkingDirectory={directory}\n" in service
        assert "re-age --stale" in service
    for unit in (repair, update, re_age):
        assert 'Environment="FACTORY_TURSO_URL=https://store.example/a%%20b"' in unit
        assert 'Environment="FACTORY_TURSO_TOKEN_FILE=/keys/store"' in unit
        assert "never-copied" not in unit
        assert "FACTORY_STATE_SQLITE" not in unit
    assert any("enable --now" in call for call in computer.called())


def test_services_install_the_local_factory_units_from_the_repo(computer: Computer) -> None:
    _git(computer.adopter, "remote", "add", "origin", "git@github.com:JoshCLWren/comic-pile.git")
    _stub(computer.bin / "systemctl", f'echo "systemctl $*" >>"{computer.calls}"')
    _stub(computer.bin / "loginctl", f'echo "loginctl $1" >>"{computer.calls}"; echo no')
    env = {
        **computer.env(),
        "XDG_CONFIG_HOME": str(computer.tmp / "config"),
        "FACTORY_TURSO_URL": "http://127.0.0.1:18090",
    }
    units = computer.tmp / "config/systemd/user"
    subprocess.run([str(INSTALL / "services.sh"), str(computer.adopter)], env=env, check=True)
    repo = INSTALL.parents[1]
    for name in (
        "factory-store-sqld.service", "factory-store-proxy.service",
        "factory-store-backup.service", "factory-store-backup.timer",
        "factory-store-turso.service", "factory-store-turso.timer",
        "factory-github-webhook.service", "factory-github-catchup.service",
        "factory-github-catchup.timer", "coordinator-ask.service",
        "coordinator-handout.service", "coordinator-tick.service",
        "coordinator-ask.timer", "coordinator-handout.timer", "coordinator-tick.timer",
        "rotisserie-factory-watchdog.service", "rotisserie-factory-watchdog.timer",
    ):
        assert (units / name).is_file(), name
    coordinator = (units / "coordinator-handout.service").read_text(encoding="utf-8")
    assert f'"{repo}/factory/local/coordinator/handout.py"' in coordinator
    assert f'"{computer.bin}/python"' in coordinator
    assert f'"{repo}/factory/local/store/backup.py"' in (units / "factory-store-backup.service").read_text(encoding="utf-8")
    assert f'"{repo}/factory/local/store/turso_sync.py"' in (units / "factory-store-turso.service").read_text(encoding="utf-8")
    assert f'"{repo}/factory/local/store/auth_proxy.py"' in (units / "factory-store-proxy.service").read_text(encoding="utf-8")
    webhook = (units / "factory-github-webhook.service").read_text(encoding="utf-8")
    assert f'"{computer.bin}/python"' in webhook
    assert f'"{repo}/factory/.github/scripts/factory_github_webhook.py"' in webhook
    assert '--repo "JoshCLWren/comic-pile"' in webhook
    assert '--repo "JoshCLWren/comic-pile.git"' not in webhook
    assert 'FACTORY_REPO=JoshCLWren/comic-pile"' in coordinator
