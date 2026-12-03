"""Local incremental sync state store (`state.json`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .utils import atomic_write_text


class SyncStateStore:
    """Persistent JSON watermark and path-tracking store for incremental sync."""

    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path
        self.entries: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.state_path.is_file():
            return
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        entries = data.get("entries")
        if isinstance(entries, dict):
            self.entries = entries

    def get(self, state_key: str) -> dict[str, Any] | None:
        return self.entries.get(state_key)

    def set(self, state_key: str, entry: dict[str, Any]) -> None:
        self.entries[state_key] = entry

    def delete(self, state_key: str) -> None:
        self.entries.pop(state_key, None)

    def save(self) -> None:
        payload = {
            "schema_version": 1,
            "entries": self.entries,
        }
        atomic_write_text(
            self.state_path,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        )
