"""Raw-media-type response helper for the scripted GitHub test double."""

from __future__ import annotations

import base64
import json
from collections.abc import Sequence


def raw_response(argv: Sequence[str], found: object) -> str:
    """Serve the raw media type: a legacy base64 envelope decodes to its file text."""
    raw = any("Accept: application/vnd.github.raw" in item for item in argv)
    if raw and isinstance(found, dict) and set(found) == {"content"}:
        return base64.b64decode(str(found.get("content", ""))).decode()
    return json.dumps(found)
