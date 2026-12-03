"""Abstract base adapter for two-stage lazy session loading."""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..models import NormalizedSession, SessionMeta


class BaseAdapter(ABC):
    """Base interface that every agent source adapter must implement."""

    name: str

    @abstractmethod
    def list_sessions(self) -> list[SessionMeta]:
        """Return lightweight metadata for all eligible sessions without parsing full transcripts."""

    @abstractmethod
    def load_session(self, meta: SessionMeta) -> NormalizedSession | None:
        """Load full conversation turns for the specified session."""
