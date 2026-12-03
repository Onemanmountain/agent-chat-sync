"""Configuration dataclasses and JSON config loader."""

from __future__ import annotations

import json
import socket
from dataclasses import dataclass
from pathlib import Path


def default_state_path() -> Path:
    return Path.home() / ".config" / "agent-chat-sync" / "state.json"


@dataclass
class SyncConfig:
    """Runtime configuration for `SyncEngine`."""

    machine: str
    sync_root: Path
    state_path: Path
    idle_seconds: int = 1200
    detail: str = "compact"
    enabled_agents: tuple[str, ...] = ("antigravity", "codex", "hermes")
    ignore_idle: bool = False
    gemini_dir: Path | None = None
    codex_dir: Path | None = None
    hermes_dir: Path | None = None

    @classmethod
    def from_json_file(cls, path: Path) -> "SyncConfig":
        data = json.loads(path.read_text(encoding="utf-8"))
        agents = data.get("enabled_agents") or ("antigravity", "codex", "hermes")
        return cls(
            machine=str(data.get("machine") or socket.gethostname()),
            sync_root=Path(data["sync_root"]),
            state_path=Path(data.get("state_path") or default_state_path()),
            idle_seconds=int(data.get("idle_seconds", 1200)),
            detail=str(data.get("detail") or "compact"),
            enabled_agents=tuple(str(a) for a in agents),
            ignore_idle=bool(data.get("ignore_idle", False)),
            gemini_dir=Path(data["gemini_dir"]) if data.get("gemini_dir") else None,
            codex_dir=Path(data["codex_dir"]) if data.get("codex_dir") else None,
            hermes_dir=Path(data["hermes_dir"]) if data.get("hermes_dir") else None,
        )
