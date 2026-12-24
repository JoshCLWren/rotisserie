"""The prototype suite gets the same store scrub as the others."""

from __future__ import annotations

import os


def test_no_store_settings_reach_the_prototype_suite() -> None:
    names = ("FACTORY_TURSO_URL", "FACTORY_TURSO_TOKEN_FILE", "FACTORY_STATE_SQLITE")
    assert not [name for name in names if name in os.environ]
