"""Admit one merge-drain fallback check per repository per five-minute window."""

from __future__ import annotations

from factory_adopter import repository
from factory_turso_cursors import claim_interval

if __name__ == "__main__":
    print("due" if claim_interval(repository(), "merge-drain-cadence", 300) else "coalesced")
