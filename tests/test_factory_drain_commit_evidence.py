"""The drain must not authorize a PR from a capped commit history."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_factory_console import fake  # type: ignore[import-not-found]

__all__ = ["fake"]
