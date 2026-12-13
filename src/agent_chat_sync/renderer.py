"""Unified Markdown path builder and renderer following docs/SPEC.md."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from .models import NormalizedSession, SessionMeta, Turn
from .utils import (
    demote_markdown_headings,
    fenced_block,
    fmt_iso,
    fold_adjacent_tool_names,
    sanitize_segment,
    short_session_id,
    yaml_quote,
)

RENDERER_VERSION = 3


def _format_turn_timestamp(turn: Turn) -> str:
    """Format turn timestamp, showing start-end range for multi-second assistant turns."""
    if turn.timestamp is None:
        return "未知时间"
    start_str = turn.timestamp.strftime("%Y-%m-%d %H:%M:%S")
    if turn.role == "assistant" and turn.end_timestamp is not None:
        end_dt = turn.end_timestamp
        if end_dt > turn.timestamp:
            end_full = end_dt.strftime("%Y-%m-%d %H:%M:%S")
            if end_full != start_str:
                if end_dt.date() == turn.timestamp.date():
                    return f"{start_str} - {end_dt.strftime('%H:%M:%S')}"
                return f"{start_str} - {end_full}"
    return start_str


def build_rel_path(meta: SessionMeta) -> Path:
    """Build relative path inside `<sync_root>/<machine>/` for a session."""
    date_str = meta.created_at.strftime("%Y-%m-%d")
    title_part = sanitize_segment(meta.title, max_len=50, fallback="untitled")
    sid_part = short_session_id(meta.session_id)
    if meta.agent == "hermes":
        src_part = sanitize_segment(meta.source, max_len=20, fallback="app")
        fname = f"{date_str}_{src_part}_{title_part}_{sid_part}.md"
    else:
        fname = f"{date_str}_{title_part}_{sid_part}.md"

    parts = [meta.agent]
    if meta.project:
        parts.append(sanitize_segment(meta.project, max_len=60, fallback="project"))
    parts.append(fname)
    return Path(*parts)


def filter_visible_turns(turns: list[Turn], detail: str) -> list[Turn]:
    """Filter turns that have renderable content for the selected detail mode."""
    visible: list[Turn] = []
    for turn in turns:
        if detail == "compact":
            has_body = bool(turn.content.strip())
            has_tools = bool(turn.tool_calls) and turn.role == "assistant"
            if not has_body and not has_tools:
                continue
        elif not (turn.content.strip() or turn.thinking.strip() or turn.tool_calls):
            continue
        visible.append(turn)
    return visible


def render_markdown(
    machine: str,
    sess: NormalizedSession,
    synced_at: dt.datetime,
    detail: str = "compact",
) -> tuple[str, int]:
    """Render a normalized session to Markdown and return (text, visible_turn_count)."""
    meta = sess.meta
    visible_turns = filter_visible_turns(sess.turns, detail)
    msg_count = len(visible_turns)

    lines = [
        "---",
        "schema_version: 1",
        f"machine: {yaml_quote(machine)}",
        f"agent: {yaml_quote(meta.agent)}",
        f"source: {yaml_quote(meta.source)}",
        f"project: {yaml_quote(meta.project)}",
        f"project_id: {yaml_quote(meta.project_id)}",
        f"cwd: {yaml_quote(meta.cwd)}",
        f"session_id: {yaml_quote(meta.session_id)}",
        f"parent_session_id: {yaml_quote(meta.parent_session_id)}",
        f"title: {yaml_quote(meta.title)}",
        f"created_at: {yaml_quote(fmt_iso(meta.created_at))}",
        f"updated_at: {yaml_quote(fmt_iso(meta.updated_at))}",
        f"synced_at: {yaml_quote(fmt_iso(synced_at))}",
        f"message_count: {msg_count}",
        f"model: {yaml_quote(meta.model)}",
        "---",
        "",
        f"# {meta.title or '未命名会话'}",
        "",
    ]

    for idx, turn in enumerate(visible_turns, start=1):
        ts_label = _format_turn_timestamp(turn)
        if turn.role == "user":
            role_label = "用户"
        elif turn.role == "system_error":
            role_label = "系统错误"
        else:
            role_label = "智能体"
        lines.append(f"## 轮次 {idx} · {role_label} ({ts_label})")
        lines.append("")

        if detail == "full":
            if turn.thinking.strip():
                lines.append("### 思考过程")
                lines.append("")
                lines.append(demote_markdown_headings(turn.thinking.strip(), 4))
                lines.append("")
            for tc in turn.tool_calls:
                lines.append(f"### 工具调用: {tc.name or 'unknown'}")
                lines.append("")
                if tc.arguments.strip():
                    lines.append("**参数：**")
                    lines.append("")
                    lang = "json" if tc.arguments.lstrip().startswith(("{", "[")) else "text"
                    lines.append(fenced_block(tc.arguments, lang))
                    lines.append("")
                if tc.output.strip():
                    lines.append("**输出：**")
                    lines.append("")
                    lines.append(fenced_block(tc.output, "text"))
                    lines.append("")
        elif turn.tool_calls and turn.role == "assistant":
            lines.append("### 工具调用")
            lines.append("")
            for item in fold_adjacent_tool_names([tc.name for tc in turn.tool_calls]):
                lines.append(f"- {item}")
            lines.append("")

        if turn.content.strip():
            if turn.role == "assistant":
                lines.append("### 回复正文")
                lines.append("")
            lines.append(demote_markdown_headings(turn.content.strip(), 4))
            lines.append("")

    return "\n".join(lines).rstrip() + "\n", msg_count
