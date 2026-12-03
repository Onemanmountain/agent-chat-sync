"""Agent adapter registry."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

from .antigravity import AntigravityAdapter
from .base import BaseAdapter
from .codex import CodexAdapter
from .hermes import HermesAdapter


def create_default_adapters(
    enabled: Iterable[str] | None = None,
    gemini_dir: Path | None = None,
    codex_dir: Path | None = None,
    hermes_dir: Path | None = None,
) -> list[BaseAdapter]:
    """Instantiate configured source adapters in deterministic order."""
    all_adapters: dict[str, BaseAdapter] = {
        "antigravity": AntigravityAdapter(gemini_dir=gemini_dir),
        "codex": CodexAdapter(codex_dir=codex_dir),
        "hermes": HermesAdapter(hermes_dir=hermes_dir),
    }
    if enabled is None:
        return list(all_adapters.values())
    result: list[BaseAdapter] = []
    for name in enabled:
        key = name.strip().lower()
        if key not in all_adapters:
            raise ValueError(f"未知的智能体适配器: {name}")
        result.append(all_adapters[key])
    return result
