"""The services that keep baste current and the board live."""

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
        self.calls = tmp / "calls"
        self.calls.touch()
        source = tmp / "source"
        scripts = source / "factory/install"
        scripts.mkdir(parents=True)
        for name in ("update-baste.sh", "board-live.sh"):
            shutil.copy(INSTALL / name, scripts / name)
        _stub(scripts / "overlay.sh", f'echo "overlay $1" >>{self.calls}')
        _git(source, "init", "-qb", "main")
        _git(source, "add", "-A")
        _git(source, "commit", "-qm", "one")
        self.source = source
        self.checkout = tmp / "checkout"
        subprocess.run([*GIT, "clone", "-q", str(source), str(self.checkout)], check=True)
        self.adopter = tmp / "adopter"
        self.bin = tmp / "bin"
        self.built = tmp / "built"
        version = f'echo "built from $(cat {self.built}) on main, clean, 1m ago"'
        _stub(self.bin / "baste", version)
        _stub(self.adopter / ".venv/bin/baste", version)
        _stub(
            self.bin / "uv",
            f'[ "$*" = "tool dir --bin" ] && {{ echo {self.bin}; exit; }}\necho "uv $*" >>{self.calls}',
        )
        self.install(_git(source, "rev-parse", "HEAD"))

    def install(self, commit: str) -> None:
        self.built.write_text(commit[:7], encoding="utf-8")

    def merge(self) -> None:
        _git(self.source, "commit", "-q", "--allow-empty", "-m", "two")

    def env(self) -> dict[str, str]:
        return {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "XDG_RUNTIME_DIR": str(self.tmp),
            "BOARD_LIVE_INTERVAL": "0",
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
    return Computer(tmp_path)


def test_a_current_install_is_left_alone(computer: Computer) -> None:
    assert computer.update().returncode == 0
    assert computer.called() == []


def test_a_merge_updates_both_installs_and_the_overlay(computer: Computer) -> None:
    computer.merge()
    done = computer.update()
    assert done.returncode == 0, done.stderr
    tool, adopter, overlay = computer.called()
    assert tool.startswith("uv tool install")
    assert str(computer.adopter / ".venv/bin/python") in adopter
    assert overlay == f"overlay {computer.adopter}"
    merged = _git(computer.source, "rev-parse", "HEAD")
    assert _git(computer.checkout, "rev-parse", "HEAD") == merged


@pytest.mark.parametrize("problem", ["edited", "branch"])
def test_a_checkout_in_use_is_refused_and_kept(computer: Computer, problem: str) -> None:
    computer.merge()
    script = computer.checkout / "factory/install/board-live.sh"
    if problem == "edited":
        script.write_text(script.read_text(encoding="utf-8") + "# mine\n", encoding="utf-8")
    else:
        _git(computer.checkout, "switch", "-qc", "mine")
    before = _git(computer.checkout, "rev-parse", "HEAD")
    done = computer.update()
    assert done.returncode == 1
    assert "baste was not updated" in done.stderr
    assert computer.called() == []
    assert _git(computer.checkout, "rev-parse", "HEAD") == before


def _live(computer: Computer, answers: list[str]) -> subprocess.CompletedProcess[str]:
    """Run the loop over scripted GitHub answers; the last one ends it by updating the script."""
    script = computer.checkout / "factory/install/board-live.sh"
    replies = computer.tmp / "replies"
    replies.write_text("\n".join(answers) + "\n", encoding="utf-8")
    _stub(
        computer.bin / "gh",
        f'read -r reply <{replies}; sed -i 1d {replies}\n'
        f'[ -s {replies} ] || echo "# new version" >>{script}\n'
        r'[ "$reply" = same ] && printf "HTTP/2.0 304 Not Modified\r\n\r\n" && exit 1'
        "\n"
        r'printf "HTTP/2.0 200 OK\r\nEtag: %s\r\n\r\n[]" "$reply"',
    )
    _stub(
        computer.adopter / ".venv/bin/baste",
        f'echo "baste $1" >>{computer.calls}; [ "$1" = answer ] && echo "No command is waiting."; exit 0',
    )
    return subprocess.run(
        [str(script), str(computer.adopter), "7"],
        text=True, capture_output=True, env=computer.env(), check=False,
    )


def test_the_board_is_published_once_per_change(computer: Computer) -> None:
    done = _live(computer, ['"a"', "same", '"a"', '"b"'])
    assert done.returncode == 0, done.stderr
    assert computer.called() == ["baste answer", "baste board"] * 2
    assert "restarting" in done.stdout


def test_a_second_copy_for_the_same_board_stops(computer: Computer) -> None:
    lock = computer.tmp / "rotisserie-board-live-7.lock"
    script = computer.checkout / "factory/install/board-live.sh"
    done = subprocess.run(
        ["flock", str(lock), str(script), str(computer.adopter), "7"],
        text=True, capture_output=True, env=computer.env(), check=False,
    )
    assert done.returncode == 1
    assert "already running" in done.stdout


def test_services_name_the_checkout_and_the_board(computer: Computer) -> None:
    _stub(computer.bin / "systemctl", f'echo "systemctl $*" >>{computer.calls}')
    env = {**computer.env(), "XDG_CONFIG_HOME": str(computer.tmp / "config")}
    subprocess.run([str(INSTALL / "services.sh"), str(computer.adopter), "7"], env=env, check=True)
    units = computer.tmp / "config/systemd/user"
    live = (units / "rotisserie-board-live.service").read_text(encoding="utf-8")
    assert f'ExecStart="{INSTALL}/board-live.sh" "{computer.adopter}" 7' in live
    assert "Restart=always" in live
    update = (units / "rotisserie-update.service").read_text(encoding="utf-8")
    assert f'ExecStart="{INSTALL}/update-baste.sh" "{computer.adopter}"' in update
    assert any("enable --now" in call for call in computer.called())
