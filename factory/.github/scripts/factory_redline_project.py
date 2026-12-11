"""Reject local OpenCode routing overrides that a global exact-model pin cannot control.

System config wins over all others. Project JSON/JSONC and agent definitions
win over the user's global defaults. For a redline attempt only, accept a
small set of plainly non-routing settings; do not rewrite adopter files or
install managed machine configuration.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

# These documented V2 fields cannot select providers/models/agents or
# run executable code. Treat all other settings as requiring explicit proof.
SAFE = frozenset({"$schema", "instructions", "theme", "share", "snapshot", "default_agent"})
LIMIT = 128 * 1024


def _read(path: Path) -> str:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > LIMIT:
        raise ValueError("redline cannot verify an OpenCode config file")
    with path.open(encoding="utf-8") as handle:
        text = handle.read(LIMIT + 1)
    if len(text) > LIMIT:
        raise ValueError("redline cannot verify an oversized OpenCode config file")
    return text


def _config(path: Path, runtime: str) -> None:
    """Parse plain JSON in either extension; never guess semantics on parse failure."""
    try:
        data = json.loads(_read(path))
    except (ValueError, OSError) as exc:
        raise ValueError("cannot verify project OpenCode config for exact redline") from exc
    if not isinstance(data, dict) or set(data) - SAFE - {"model"}:
        raise ValueError("project OpenCode settings can override the exact redline route")
    if "default_agent" in data and data["default_agent"] != "build":
        raise ValueError("project changes the redline default agent")
    if "model" in data and data["model"] != runtime:
        raise ValueError("project changes the exact redline model")


def _safe_agent(body: str) -> bool:
    """Recognize only plain prose or this narrow, non-routing YAML subset."""
    lines = body.splitlines()
    if not lines or lines[0].strip() != "---":
        return not body.lstrip("\ufeff \t\r\n").startswith("---")
    mode = ""
    for line in lines[1:]:
        if line == "---":
            return True
        if re.fullmatch(r"description: [A-Za-z0-9][A-Za-z0-9 ,./_-]*", line):
            mode = ""
        elif re.fullmatch(r"mode: (primary|subagent|all)", line):
            mode = ""
        elif line == "permission:":
            mode = "permission"
        elif mode and re.fullmatch(r"  [a-z_]+: (allow|deny|ask)", line):
            mode = "permission"
        elif mode and line == "  bash:":
            mode = "bash"
        elif mode == "bash" and re.fullmatch(r'    "[a-zA-Z0-9 ./*_-]+": (allow|deny|ask)', line):
            pass
        else:
            return False
    return False


def check_project(runtime: str, cwd: Path | None = None, *, system: Path = Path("/etc/opencode")) -> None:
    if any(os.environ.get(key) for key in ("OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG_CONTENT")):
        raise ValueError("custom OpenCode config location cannot be verified for redline")
    here = (cwd or Path.cwd()).resolve()
    for parent in (here, *here.parents):
        for filename in ("opencode.json", "opencode.jsonc"):
            path = parent / filename
            if path.exists() or path.is_symlink():
                _config(path, runtime)
    for directory in (system, *(p / ".opencode" for p in (here, *here.parents))):
        if directory.is_symlink():
            raise ValueError("cannot verify symlinked OpenCode project settings")
        for filename in ("opencode.json", "opencode.jsonc"):
            path = directory / filename
            if path.exists() or path.is_symlink():
                _config(path, runtime)
        for key in ("plugins", "plugin", "agents", "agent", "modes", "mode"):
            subdir = directory / key
            if subdir.is_symlink():
                raise ValueError("cannot verify redirected OpenCode overrides")
            if not subdir.is_dir():
                continue
            for path in subdir.iterdir():
                if key.startswith("plugin") or path.suffix != ".md" or path.is_symlink():
                    raise ValueError("unverified project OpenCode routing override")
                # Plain project prose is fine. Any model-bearing agent override
                # needs a separate review; don't approximate a YAML evaluator.
                body = _read(path)
                if not _safe_agent(body):
                    raise ValueError("project OpenCode agent may override exact redline model")
