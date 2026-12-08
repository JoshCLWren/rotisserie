"""The alert record every health check returns."""

from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Alert:
    key: str
    kind: str
    text: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)
