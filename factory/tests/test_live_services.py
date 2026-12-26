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
        self.interval = "0"
        self.refresh_interval = "0"
        self.calls = tmp / "calls"
        self.calls.touch()
        source = tmp / "source"
        scripts = source / "factory/install"
        scripts.mkdir(parents=True)
        for name in ("update-baste.sh", "board-live.sh"):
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
    tool, adopter, overlay = computer.called()
    assert tool.startswith("uv tool install")
    assert str(computer.adopter / ".venv/bin/python") in adopter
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


def test_a_commit_that_is_not_on_main_is_not_installed(computer: Computer) -> None:
    _git(computer.checkout, "commit", "-q", "--allow-empty", "-m", "mine")
    done = computer.update()
    assert done.returncode == 1
    assert "not on origin/main" in done.stderr
    assert computer.called() == []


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


def _live(
    computer: Computer,
    answers: list[str],
    board: str = "exit 0",
    labels: str = 'echo "No label changes needed."; exit 0',
    answer: str = 'echo "No command is waiting."',
    spare: str = "true",
) -> subprocess.CompletedProcess[str]:
    """Run the loop over scripted GitHub answers; the last one ends it by updating the script."""
    script = computer.checkout / "factory/install/board-live.sh"
    replies = computer.tmp / "replies"
    replies.write_text("\n".join(answers) + "\n", encoding="utf-8")
    _stub(
        computer.bin / "gh",
        f'[ "$2" = rate_limit ] && {{ echo {spare}; exit; }}\n'
        f'read -r reply <"{replies}"; sed -i 1d "{replies}"\n'
        f'[ -s "{replies}" ] || echo "# new version" >>"{script}"\n'
        r'[ "$reply" = same ] && printf "HTTP/2.0 304 Not Modified\r\n\r\n" && exit 1'
        "\n"
        r'printf "HTTP/2.0 200 OK\r\nEtag: %s\r\n\r\n[]" "$reply"',
    )
    _stub(
        computer.adopter / ".venv/bin/baste",
        f'echo "baste $1" >>"{computer.calls}"; [ "$1" = answer ] && {{ {answer}; exit; }}\n'
        f'[ "$1" = labels ] && {{ {labels}; }}\n'
        f"{board}",
    )
    return subprocess.run(
        [str(script), str(computer.adopter), "7"],
        text=True, capture_output=True, env=computer.env(), check=False,
    )


def test_two_changes_refresh_the_board_twice_and_repair_once(computer: Computer) -> None:
    done = _live(computer, ['"a"', "same", '"a"', '"b"'])
    assert done.returncode == 0, done.stderr
    calls = computer.called()
    assert calls.count("baste answer") == 2
    assert calls.count("baste board") == 2
    assert calls.count("baste labels") == 1
    assert calls.index("baste board") < calls.index("baste labels")
    assert "restarting" in done.stdout


def test_a_pass_with_no_change_still_repairs_and_does_not_refresh_the_board(
    computer: Computer,
) -> None:
    done = _live(computer, ["same", "same"])
    assert done.returncode == 0, done.stderr
    calls = computer.called()
    assert calls.count("baste board") == 0
    assert calls.count("baste labels") == 1


def test_a_slow_repair_does_not_hold_up_the_next_board_refresh(computer: Computer) -> None:
    started = computer.tmp / "repair-started"
    gate = computer.tmp / "repair-gate"
    labels = (
        f'touch "{started}"\n'
        f'until [ -e "{gate}" ]; do :; done\n'
        'echo "No label changes needed."\nexit 0'
    )
    board = (
        f'if [ "$(grep -c "^baste board$" "{computer.calls}")" -ge 2 ]; then\n'
        f'  until [ -e "{started}" ]; do :; done\n'
        f'  touch "{gate}"\n'
        "fi\nexit 0"
    )
    done = _live(computer, ['"a"', '"b"', "same"], board=board, labels=labels)
    assert done.returncode == 0, done.stderr
    calls = computer.called()
    assert calls.count("baste board") == 2
    assert calls.count("baste labels") == 1
    assert started.exists()
    assert gate.exists()


def test_a_failing_board_is_retried_more_and_more_slowly(computer: Computer) -> None:
    _stub(computer.bin / "sleep", f'echo "sleep $1" >>"{computer.calls}"')
    computer.interval = "5"
    fails_until_c = f'[ "$(grep -c "baste board" "{computer.calls}")" -gt 3 ]'
    done = _live(computer, ['"a"', '"a"', '"a"', '"a"', "same"], board=fails_until_c)
    assert done.returncode == 0, done.stderr
    waits = [call for call in computer.called() if call.startswith("sleep")]
    assert waits == ["sleep 10", "sleep 20", "sleep 40", "sleep 5", "sleep 5"]


def test_claims_are_answered_when_little_of_the_limit_is_left(computer: Computer) -> None:
    done = _live(computer, ['"a"', '"b"', "same"], spare="false")
    assert done.returncode == 0, done.stderr
    assert set(computer.called()) == {"baste answer"}
    assert computer.called().count("baste answer") == 2


def test_many_changes_share_one_board_refresh(computer: Computer) -> None:
    computer.refresh_interval = "3600"
    done = _live(computer, ['"a"', '"b"', '"c"', "same"])
    assert done.returncode == 0, done.stderr
    assert computer.called().count("baste answer") == 3
    assert computer.called().count("baste board") == 1


def test_a_failed_answer_is_tried_again_for_the_same_change(computer: Computer) -> None:
    fails_once = f'[ "$(grep -c "baste answer" "{computer.calls}")" -gt 1 ]'
    done = _live(computer, ['"a"', '"a"', '"a"', "same"], answer=fails_once)
    assert done.returncode == 0, done.stderr
    assert computer.called().count("baste answer") == 2


def test_a_second_copy_for_the_same_board_stops(computer: Computer) -> None:
    folder = subprocess.run(["cksum"], input=f"{computer.adopter}\n", text=True, capture_output=True, check=True)
    lock = computer.tmp / f"rotisserie-board-live-{folder.stdout.split()[0]}-7.lock"
    script = computer.checkout / "factory/install/board-live.sh"
    done = subprocess.run(
        ["flock", str(lock), str(script), str(computer.adopter), "7"],
        text=True, capture_output=True, env=computer.env(), check=False,
    )
    assert done.returncode == 1
    assert "already running" in done.stdout


def test_services_name_the_checkout_and_the_board(computer: Computer) -> None:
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
    subprocess.run([str(INSTALL / "services.sh"), str(computer.adopter), "7"], env=env, check=True)
    units = computer.tmp / "config/systemd/user"
    live = (units / "rotisserie-board-live.service").read_text(encoding="utf-8")
    assert f'ExecStart="{INSTALL}/board-live.sh" "{computer.adopter}" 7' in live
    assert "Restart=always\nRestartPreventExitStatus=1" in live
    assert "loginctl enable-linger" in computer.called()
    timer = (units / "rotisserie-update.timer").read_text(encoding="utf-8")
    assert "OnUnitInactiveSec=2min" in timer
    assert "WantedBy=timers.target" in timer
    update = (units / "rotisserie-update.service").read_text(encoding="utf-8")
    assert f'ExecStart="{INSTALL}/update-baste.sh" "{computer.adopter}"' in update
    re_age = (units / "rotisserie-re-age.service").read_text(encoding="utf-8")
    assert f'ExecStart="{computer.adopter}/.venv/bin/baste" re-age --stale' in re_age
    assert f"WorkingDirectory={computer.adopter}\n" in re_age
    for name, directory in (
        ("rotisserie-re-age", computer.adopter),
        ("rotisserie-re-age-self", INSTALL.parents[1]),
    ):
        assert "OnUnitInactiveSec=1h" in (units / f"{name}.timer").read_text(encoding="utf-8")
        service = (units / f"{name}.service").read_text(encoding="utf-8")
        assert f"WorkingDirectory={directory}\n" in service
        assert "re-age --stale" in service
    for unit in (live, update, re_age):
        assert 'Environment="FACTORY_TURSO_URL=https://store.example/a%%20b"' in unit
        assert 'Environment="FACTORY_TURSO_TOKEN_FILE=/keys/store"' in unit
        assert "never-copied" not in unit
        assert "FACTORY_STATE_SQLITE" not in unit
    assert any("enable --now" in call for call in computer.called())
