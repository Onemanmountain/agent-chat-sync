"""Normalized data models for multi-agent session archiving."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ToolInvocation:
    """Single tool invocation and its optional output."""

    name: str
    arguments: str = ""
    output: str = ""


@dataclass
class Turn:
    """Single conversation turn."""

    role: str  # "user" | "assistant" | "system_error"
    timestamp: dt.datetime | None
    end_timestamp: dt.datetime | None = None
    content: str = ""
    thinking: str = ""
    tool_calls: list[ToolInvocation] = field(default_factory=list)


@dataclass
class SessionMeta:
    """Lightweight session metadata used for two-stage lazy loading."""

    agent: str
    source: str
    session_id: str
    parent_session_id: str
    project: str
    project_id: str
    cwd: str
    title: str
    created_at: dt.datetime
    updated_at: dt.datetime
    model: str = ""
    locator: str = ""

    @property
    def state_key(self) -> str:
        return f"{self.agent}:{self.session_id}"


@dataclass
class NormalizedSession:
    """Full normalized conversation ready for rendering."""

    meta: SessionMeta
    turns: list[Turn] = field(default_factory=list)

    @property
    def message_count(self) -> int:
        return len(self.turns)


@dataclass
class SyncStats:
    """Summary counters produced by a single sync run."""

    machine: str
    detail: str
    discovered: int = 0
    exported_new: int = 0
    exported_updated: int = 0
    moved: int = 0
    removed: int = 0
    skipped_active: int = 0
    skipped_unchanged: int = 0
    skipped_empty: int = 0
    catalog_updated: bool = False
    duration_seconds: float = 0.0
    by_agent: dict[str, dict[str, int]] = field(default_factory=dict)
    synced_sessions: list[dict[str, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def ensure_agent(self, agent: str) -> dict[str, int]:
        if agent not in self.by_agent:
            self.by_agent[agent] = {
                "discovered": 0,
                "exported_new": 0,
                "exported_updated": 0,
                "moved": 0,
                "removed": 0,
                "skipped_active": 0,
                "skipped_unchanged": 0,
                "skipped_empty": 0,
            }
        return self.by_agent[agent]
