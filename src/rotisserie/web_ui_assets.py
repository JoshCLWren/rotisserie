"""Collect the control-room script from its thin entry and per-view modules.

``web_ui.js`` lists its modules as ``WEB_UI_MODULES``. The local server and the
hosted control-room builder both serve the collected text as one classic
script, so the page contract stays ``<script src="/web_ui.js"></script>``.
"""

from __future__ import annotations

import json
import re
from importlib.resources import files

_ENTRY = "web_ui.js"
_MODULE_LIST = re.compile(r"const WEB_UI_MODULES = (\[.*?\]);", re.DOTALL)


def module_names() -> tuple[str, ...]:
    """Return the ordered module paths declared by the thin ``web_ui.js`` entry."""
    entry = files("rotisserie").joinpath(_ENTRY).read_text(encoding="utf-8")
    found = _MODULE_LIST.search(entry)
    if found is None:
        raise RuntimeError("web_ui.js must declare const WEB_UI_MODULES = [...];")
    raw: object = json.loads(found.group(1))
    if not isinstance(raw, list):
        raise RuntimeError("web_ui.js WEB_UI_MODULES must be a JSON array of module paths")
    names: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.startswith("web_ui/") or not item.endswith(".js"):
            raise RuntimeError(f"Invalid control-room module entry: {item!r}")
        names.append(item)
    if not names:
        raise RuntimeError("web_ui.js declares no control-room modules")
    return tuple(names)


def script_text() -> str:
    """Return the entry followed by every module, ready to serve as one script."""
    package = files("rotisserie")
    parts = [package.joinpath(_ENTRY).read_text(encoding="utf-8").rstrip("\n")]
    for name in module_names():
        parts.append(package.joinpath(name).read_text(encoding="utf-8").rstrip("\n"))
    return "\n".join(parts) + "\n"


def script_bytes() -> bytes:
    """Return the collected script encoded for the local HTTP server."""
    return script_text().encode("utf-8")
