"""Single-writer per-machine CATALOG.jsonl and INDEX.md generator."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

from .utils import atomic_write_text, fmt_iso


def write_catalog_and_index(
    machine_dir: Path,
    machine: str,
    state_entries: dict[str, dict[str, Any]],
    synced_at: dt.datetime,
    detail: str,
) -> tuple[Path, Path]:
    """Atomically write `<machine>/CATALOG.jsonl` and `<machine>/INDEX.md`."""
    active_records = [
        rec
        for rec in state_entries.values()
        if not rec.get("empty") and rec.get("rel_path")
    ]
    active_records.sort(
        key=lambda r: (
            str(r.get("updated_at") or ""),
            str(r.get("created_at") or ""),
            str(r.get("session_id") or ""),
        ),
        reverse=True,
    )

    catalog_path = machine_dir / "CATALOG.jsonl"
    catalog_lines: list[str] = []
    for rec in active_records:
        row = {
            "date": rec.get("date", ""),
            "created_at": rec.get("created_at", ""),
            "updated_at": rec.get("updated_at", ""),
            "machine": machine,
            "agent": rec.get("agent", ""),
            "source": rec.get("source", ""),
            "project": rec.get("project", ""),
            "title": rec.get("title", ""),
            "session_id": rec.get("session_id", ""),
            "parent_session_id": rec.get("parent_session_id", ""),
            "message_count": rec.get("message_count", 0),
            "rel_path": rec.get("rel_path", ""),
        }
        catalog_lines.append(json.dumps(row, ensure_ascii=False))
    atomic_write_text(
        catalog_path,
        ("\n".join(catalog_lines) + "\n") if catalog_lines else "",
    )

    index_path = machine_dir / "INDEX.md"
    idx_lines = [
        f"# 会话归档索引 ({machine})",
        "",
        f"生成时间：{fmt_iso(synced_at)}（共 {len(active_records)} 条会话，模式：`{detail}`）",
        "",
        "| 日期 | 智能体 | 来源 | 项目 | 标题 | 轮次 | 更新时间 | 相对路径 |",
        "| :--- | :--- | :--- | :--- | :--- | ---: | :--- | :--- |",
    ]
    for rec in active_records:
        proj = rec.get("project") or "（无项目）"
        title = str(rec.get("title") or "").replace("|", "\\|")
        idx_lines.append(
            f"| {rec.get('date', '')} | {rec.get('agent', '')} | {rec.get('source', '')} | "
            f"{proj} | {title} | {rec.get('message_count', 0)} | {rec.get('updated_at', '')} | "
            f"`{rec.get('rel_path', '')}` |"
        )
    atomic_write_text(index_path, "\n".join(idx_lines) + "\n")
    return catalog_path, index_path
