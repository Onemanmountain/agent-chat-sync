#!/usr/bin/env python3
"""Phase 1 read-only three-source probe and sample Markdown exporter.

Strictly read-only against local Codex, Hermes Agent, and Antigravity stores.
Exports representative samples to ./samples/<machine>/ (gitignored) for review.
"""

from __future__ import annotations

import argparse
import datetime as dt
import glob
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

LOCAL_TZ = dt.datetime.now().astimezone().tzinfo or dt.timezone(dt.timedelta(hours=8))
INVALID_FS_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
WHITESPACE_RE = re.compile(r"\s+")
USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)

HERMES_EXCLUDED_SOURCES = {"cron", "tool", "subagent", "oneshot"}
HERMES_SOURCE_ALIASES = {"desktop": "app", "local": "app", "gui": "app"}
CODEX_INJECTED_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<permissions",
    "<INSTRUCTIONS>",
    "<external_codex_apps_open_page>",
)


@dataclass
class ToolInvocation:
    name: str
    arguments: str = ""
    output: str = ""


@dataclass
class Turn:
    role: str  # "user" | "assistant" | "system_error"
    timestamp: dt.datetime | None
    content: str = ""
    thinking: str = ""
    tool_calls: list[ToolInvocation] = field(default_factory=list)


@dataclass
class NormalizedSession:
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
    model: str
    turns: list[Turn] = field(default_factory=list)
    extra_meta: dict[str, Any] = field(default_factory=dict)

    @property
    def message_count(self) -> int:
        return len(self.turns)


def ro_connect(db_path: Path) -> sqlite3.Connection:
    """Open an SQLite database strictly in read-only mode."""
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=5.0)


def parse_timestamp(val: Any) -> dt.datetime | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        ts = float(val)
        if ts > 1e12:
            ts /= 1000.0
        return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).astimezone(LOCAL_TZ)
    if isinstance(val, str):
        s = val.strip()
        if s.isdigit():
            return parse_timestamp(int(s))
        # Normalize fractional seconds to max 6 digits for Python <3.11 compatibility & clean parsing
        s = s.replace("Z", "+00:00")
        m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(\.(\d+))?(.*)$", s)
        if m:
            frac = f".{m.group(4)[:6]}" if m.group(4) else ""
            tz = m.group(5).strip() or "+00:00"
            s = f"{m.group(1)}T{m.group(2)}{frac}{tz}"
        try:
            parsed = dt.datetime.fromisoformat(s)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.astimezone(LOCAL_TZ)
        except ValueError:
            return None
    return None


def fmt_iso(d: dt.datetime) -> str:
    return d.astimezone(LOCAL_TZ).isoformat(timespec="seconds")


def sanitize_segment(text: str, max_len: int = 50, fallback: str = "untitled") -> str:
    cleaned = INVALID_FS_CHARS_RE.sub("_", text or "")
    cleaned = WHITESPACE_RE.sub(" ", cleaned).strip().rstrip(". ")
    if not cleaned:
        return fallback
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(". ")
    return cleaned or fallback


def short_session_id(session_id: str) -> str:
    sid = session_id or ""
    m = re.match(r"^\d{8}_\d{6}_([A-Za-z0-9]+)$", sid)
    if m:
        return m.group(1)[:8].lower()
    clean = re.sub(r"[^A-Za-z0-9]", "", sid)
    if clean.startswith("local") and len(clean) > 13:
        clean = clean[5:]
    return (clean[:8] or "00000000").lower()


FENCE_OPEN_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
ATX_HEADING_RE = re.compile(r"^(\s{0,3})(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
SETEXT_H1_RE = re.compile(r"^\s{0,3}=+[ \t]*$")
CODEX_EXEC_TOOL_RE = re.compile(r"\btools\.([A-Za-z0-9_]+)\s*\(")


def demote_markdown_headings(text: str, target_top_level: int = 4) -> str:
    """Demote Markdown headings outside fenced code blocks so top level >= target_top_level."""
    if not text:
        return text
    lines = text.splitlines()

    # Pre-pass: convert unambiguous Setext H1 ('===') outside fences into ATX '#'
    normalized: list[str] = []
    fence_char = ""
    fence_len = 0
    i = 0
    while i < len(lines):
        line = lines[i]
        m_fence = FENCE_OPEN_RE.match(line)
        if not fence_char and m_fence:
            seq = m_fence.group(1)
            rest = m_fence.group(2)
            if not (seq[0] == "`" and "`" in rest):
                fence_char, fence_len = seq[0], len(seq)
            normalized.append(line)
            i += 1
            continue
        if fence_char:
            stripped = line.strip()
            if stripped and set(stripped) == {fence_char} and len(stripped) >= fence_len:
                fence_char, fence_len = "", 0
            normalized.append(line)
            i += 1
            continue

        if (
            i + 1 < len(lines)
            and line.strip()
            and not ATX_HEADING_RE.match(line)
            and not line.lstrip().startswith((">", "-", "*", "+", "|", "`", "~"))
            and SETEXT_H1_RE.match(lines[i + 1])
        ):
            normalized.append(f"# {line.strip()}")
            i += 2
            continue
        normalized.append(line)
        i += 1

    # First pass: find min heading level outside fenced code blocks
    min_level: int | None = None
    fence_char, fence_len = "", 0
    for line in normalized:
        m_fence = FENCE_OPEN_RE.match(line)
        if not fence_char and m_fence:
            seq, rest = m_fence.group(1), m_fence.group(2)
            if not (seq[0] == "`" and "`" in rest):
                fence_char, fence_len = seq[0], len(seq)
            continue
        if fence_char:
            stripped = line.strip()
            if stripped and set(stripped) == {fence_char} and len(stripped) >= fence_len:
                fence_char, fence_len = "", 0
            continue
        m_head = ATX_HEADING_RE.match(line)
        if m_head:
            lvl = len(m_head.group(2))
            if min_level is None or lvl < min_level:
                min_level = lvl

    if min_level is None:
        return "\n".join(normalized)

    delta = max(0, target_top_level - min_level)
    if delta == 0:
        return "\n".join(normalized)

    # Second pass: rewrite ATX headings outside fenced code blocks
    out: list[str] = []
    fence_char, fence_len = "", 0
    for line in normalized:
        m_fence = FENCE_OPEN_RE.match(line)
        if not fence_char and m_fence:
            seq, rest = m_fence.group(1), m_fence.group(2)
            if not (seq[0] == "`" and "`" in rest):
                fence_char, fence_len = seq[0], len(seq)
            out.append(line)
            continue
        if fence_char:
            stripped = line.strip()
            if stripped and set(stripped) == {fence_char} and len(stripped) >= fence_len:
                fence_char, fence_len = "", 0
            out.append(line)
            continue
        m_head = ATX_HEADING_RE.match(line)
        if m_head:
            indent, hashes, title_body = m_head.group(1), m_head.group(2), m_head.group(3).strip()
            new_lvl = len(hashes) + delta
            if new_lvl <= 6:
                out.append(f"{indent}{'#' * new_lvl} {title_body}")
            else:
                out.append(f"{indent}**{title_body}**")
        else:
            out.append(line)
    return "\n".join(out)


def fenced_block(text: str, lang: str = "text") -> str:
    body = (text or "").rstrip("\n")
    max_ticks = 2
    for m in re.finditer(r"`{3,}", body):
        max_ticks = max(max_ticks, len(m.group(0)))
    fence = "`" * (max_ticks + 1)
    return f"{fence}{lang}\n{body}\n{fence}"


def yaml_quote(val: str) -> str:
    escaped = (val or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def norm_win_path(p: str | None) -> str:
    if not p:
        return ""
    norm = os.path.normpath(p).rstrip("\\/")
    return norm.lower()


def build_rel_path(machine: str, sess: NormalizedSession) -> Path:
    date_str = sess.created_at.strftime("%Y-%m-%d")
    title_part = sanitize_segment(sess.title, max_len=50, fallback="untitled")
    sid_part = short_session_id(sess.session_id)
    if sess.agent == "hermes":
        fname = f"{date_str}_{sanitize_segment(sess.source, 20, 'app')}_{title_part}_{sid_part}.md"
    else:
        fname = f"{date_str}_{title_part}_{sid_part}.md"

    parts = [machine, sess.agent]
    if sess.project:
        parts.append(sanitize_segment(sess.project, max_len=60, fallback="project"))
    parts.append(fname)
    return Path(*parts)


def fold_adjacent_tool_names(names: list[str]) -> list[str]:
    """Collapse consecutive identical tool entries without reordering."""
    folded: list[str] = []
    i = 0
    while i < len(names):
        cur = names[i] or "unknown"
        j = i + 1
        while j < len(names) and (names[j] or "unknown") == cur:
            j += 1
        cnt = j - i
        if cnt > 1:
            if cur.endswith(")"):
                folded.append(f"{cur} [x{cnt}]")
            else:
                folded.append(f"{cur} (x{cnt})")
        else:
            folded.append(cur)
        i = j
    return folded


def render_markdown(
    machine: str,
    sess: NormalizedSession,
    synced_at: dt.datetime,
    detail: str = "compact",
) -> tuple[str, int]:
    """Render a normalized session to Markdown in 'compact' or 'full' mode."""
    visible_turns: list[Turn] = []
    for turn in sess.turns:
        if detail == "compact":
            has_body = bool(turn.content.strip())
            has_tools = bool(turn.tool_calls) and turn.role == "assistant"
            if not has_body and not has_tools:
                continue
        else:
            if not (turn.content.strip() or turn.thinking.strip() or turn.tool_calls):
                continue
        visible_turns.append(turn)

    msg_count = len(visible_turns)
    lines = [
        "---",
        "schema_version: 1",
        f"machine: {yaml_quote(machine)}",
        f"agent: {yaml_quote(sess.agent)}",
        f"source: {yaml_quote(sess.source)}",
        f"project: {yaml_quote(sess.project)}",
        f"project_id: {yaml_quote(sess.project_id)}",
        f"cwd: {yaml_quote(sess.cwd)}",
        f"session_id: {yaml_quote(sess.session_id)}",
        f"parent_session_id: {yaml_quote(sess.parent_session_id)}",
        f"title: {yaml_quote(sess.title)}",
        f"created_at: {yaml_quote(fmt_iso(sess.created_at))}",
        f"updated_at: {yaml_quote(fmt_iso(sess.updated_at))}",
        f"synced_at: {yaml_quote(fmt_iso(synced_at))}",
        f"message_count: {msg_count}",
        f"model: {yaml_quote(sess.model)}",
        "---",
        "",
        f"# {sess.title or '未命名会话'}",
        "",
    ]

    for idx, turn in enumerate(visible_turns, start=1):
        ts_label = turn.timestamp.strftime("%Y-%m-%d %H:%M:%S") if turn.timestamp else "未知时间"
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


# ---------------------------------------------------------------------------
# 1. Antigravity Probe
# ---------------------------------------------------------------------------

def load_antigravity_projects(gemini_dir: Path) -> dict[str, dict[str, Any]]:
    projects: dict[str, dict[str, Any]] = {}
    pdir = gemini_dir / "config" / "projects"
    if not pdir.is_dir():
        return projects
    for fp in sorted(pdir.glob("*.json")):
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
            pid = data.get("id") or fp.stem
            projects[pid] = data
        except Exception:
            continue
    return projects


def clean_ag_user_input(raw_content: str) -> str:
    m = USER_REQUEST_RE.search(raw_content or "")
    if m:
        return m.group(1).strip()
    return (raw_content or "").strip()


def parse_ag_transcript(log_path: Path) -> tuple[dt.datetime | None, dt.datetime | None, str, list[Turn]]:
    turns: list[Turn] = []
    first_ts: dt.datetime | None = None
    last_ts: dt.datetime | None = None
    model = ""
    current_assistant: Turn | None = None

    def flush_assistant() -> None:
        nonlocal current_assistant
        if current_assistant is not None:
            if (
                current_assistant.content.strip()
                or current_assistant.thinking.strip()
                or current_assistant.tool_calls
            ):
                turns.append(current_assistant)
            current_assistant = None

    with log_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = parse_timestamp(obj.get("created_at"))
            if ts is not None:
                if first_ts is None:
                    first_ts = ts
                last_ts = ts

            src = obj.get("source")
            typ = obj.get("type")

            if src == "USER_EXPLICIT" and typ == "USER_INPUT":
                flush_assistant()
                text = clean_ag_user_input(obj.get("content", ""))
                turns.append(Turn(role="user", timestamp=ts, content=text))
            elif src == "MODEL" and typ == "PLANNER_RESPONSE":
                if not model and obj.get("model"):
                    model = str(obj["model"])
                if current_assistant is None:
                    current_assistant = Turn(role="assistant", timestamp=ts)
                thinking = (obj.get("thinking") or "").strip()
                if thinking:
                    current_assistant.thinking = (
                        f"{current_assistant.thinking}\n\n{thinking}".strip()
                    )
                for tc in obj.get("tool_calls") or []:
                    if isinstance(tc, dict):
                        name = str(tc.get("name") or "tool")
                        args = tc.get("args")
                        args_str = (
                            json.dumps(args, ensure_ascii=False, indent=2)
                            if args is not None
                            else ""
                        )
                        current_assistant.tool_calls.append(
                            ToolInvocation(name=name, arguments=args_str)
                        )
                content = (obj.get("content") or "").strip()
                if content:
                    current_assistant.content = (
                        f"{current_assistant.content}\n\n{content}".strip()
                    )
            elif src == "MODEL" and typ == "GENERIC":
                if current_assistant is None:
                    current_assistant = Turn(role="assistant", timestamp=ts)
                out_text = (obj.get("content") or "").strip()
                if out_text:
                    # Attach output to the oldest tool_call lacking output, else create generic output block
                    attached = False
                    for tc in current_assistant.tool_calls:
                        if not tc.output:
                            tc.output = out_text
                            attached = True
                            break
                    if not attached:
                        current_assistant.tool_calls.append(
                            ToolInvocation(name="tool_output", output=out_text)
                        )
            elif typ == "ERROR_MESSAGE":
                err = (obj.get("error") or obj.get("content") or "").strip()
                if err:
                    flush_assistant()
                    turns.append(Turn(role="system_error", timestamp=ts, content=err))

    flush_assistant()
    return first_ts, last_ts, model, turns


def probe_antigravity(gemini_dir: Path) -> tuple[dict[str, Any], list[NormalizedSession]]:
    projects = load_antigravity_projects(gemini_dir)
    db_path = gemini_dir / "antigravity" / "conversation_summaries.db"
    stats: dict[str, Any] = {
        "projects_loaded": {k: v.get("name", "") for k, v in projects.items()},
        "total_summaries": 0,
        "child_conversations": 0,
        "missing_transcripts": 0,
        "used_transcript_full": 0,
        "used_transcript_fallback": 0,
        "unmapped_project_ids": set(),
        "parsed_main_sessions": 0,
    }
    sessions: list[NormalizedSession] = []
    if not db_path.is_file():
        return stats, sessions

    con = ro_connect(db_path)
    try:
        rows = con.execute(
            """
            SELECT conversation_id, title, last_modified_time, workspace_uris,
                   source, project_id, parent_conversation_id, last_user_input_time
            FROM conversation_summaries
            ORDER BY last_modified_time DESC
            """
        ).fetchall()
    finally:
        con.close()

    stats["total_summaries"] = len(rows)
    brain_dir = gemini_dir / "antigravity" / "brain"

    for cid, title, last_mod, ws_uris, src, pid, parent_cid, last_user_t in rows:
        if parent_cid:
            stats["child_conversations"] += 1
            continue  # Exclude child/subagent sessions from primary sample list

        logs_dir = brain_dir / cid / ".system_generated" / "logs"
        full_log = logs_dir / "transcript_full.jsonl"
        compact_log = logs_dir / "transcript.jsonl"
        if full_log.is_file():
            log_path = full_log
            stats["used_transcript_full"] += 1
        elif compact_log.is_file():
            log_path = compact_log
            stats["used_transcript_fallback"] += 1
        else:
            stats["missing_transcripts"] += 1
            continue

        proj_name = ""
        norm_pid = ""
        if pid and pid not in ("outside-of-project", "default-cli-project"):
            norm_pid = pid
            if pid in projects:
                proj_name = str(projects[pid].get("name") or "")
            else:
                stats["unmapped_project_ids"].add(pid)

        cwd = ""
        if ws_uris:
            try:
                uris = json.loads(ws_uris)
                if isinstance(uris, list) and uris:
                    cwd = str(uris[0])
            except Exception:
                cwd = str(ws_uris)

        first_ts, last_ts, model, turns = parse_ag_transcript(log_path)
        updated_at = parse_timestamp(last_mod) or last_ts or first_ts or dt.datetime.now(LOCAL_TZ)
        created_at = first_ts or parse_timestamp(last_user_t) or updated_at

        sessions.append(
            NormalizedSession(
                agent="antigravity",
                source=str(src or "antigravity").lower(),
                session_id=cid,
                parent_session_id=str(parent_cid or ""),
                project=proj_name,
                project_id=norm_pid,
                cwd=cwd,
                title=title or cid[:8],
                created_at=created_at,
                updated_at=updated_at,
                model=model,
                turns=turns,
            )
        )

    stats["parsed_main_sessions"] = len(sessions)
    stats["unmapped_project_ids"] = sorted(stats["unmapped_project_ids"])
    return stats, sessions


# ---------------------------------------------------------------------------
# 2. Codex Probe
# ---------------------------------------------------------------------------

def iter_rollout_lines(path: Path) -> Iterator[str]:
    if path.suffix != ".zst":
        with path.open("r", encoding="utf-8", errors="replace") as f:
            yield from f
        return

    # 1) Python 3.14+ stdlib compression.zstd
    try:
        from compression import zstd  # type: ignore

        with path.open("rb") as raw_f:
            with zstd.open(raw_f, mode="rt", encoding="utf-8", errors="replace") as txt_f:
                yield from txt_f
        return
    except ImportError:
        pass

    # 2) zstandard package
    try:
        import zstandard  # type: ignore

        dctx = zstandard.ZstdDecompressor()
        with path.open("rb") as raw_f:
            with dctx.stream_reader(raw_f) as reader:
                txt_stream = io.TextIOWrapper(reader, encoding="utf-8", errors="replace")
                yield from txt_stream
        return
    except ImportError:
        pass

    # 3) zstd CLI fallback
    zstd_bin = shutil.which("zstd")
    if zstd_bin:
        proc = subprocess.run(
            [zstd_bin, "-dc", str(path)],
            capture_output=True,
            check=True,
        )
        for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
            yield line
        return

    raise RuntimeError(f"无法解压 {path.name}：未检测到 compression.zstd、zstandard 库或 zstd 命令")


def find_latest_codex_state_db(codex_dir: Path) -> Path | None:
    candidates = []
    for fp in codex_dir.glob("state_*.sqlite"):
        m = re.match(r"state_(\d+)\.sqlite$", fp.name)
        if m:
            candidates.append((int(m.group(1)), fp))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def build_codex_project_maps(
    codex_dir: Path, state_db: Path | None
) -> tuple[dict[str, str], dict[str, str], set[str]]:
    id_to_name: dict[str, str] = {}
    thread_to_pid: dict[str, str] = {}
    projectless_ids: set[str] = set()

    gs_path = codex_dir / ".codex-global-state.json"
    if gs_path.is_file():
        gs = json.loads(gs_path.read_text(encoding="utf-8"))
        for pid, pinfo in (gs.get("local-projects") or {}).items():
            if isinstance(pinfo, dict) and pinfo.get("name"):
                id_to_name[pid] = str(pinfo["name"])
        for tid, assign in (gs.get("thread-project-assignments") or {}).items():
            if isinstance(assign, dict) and assign.get("projectId"):
                thread_to_pid[tid] = str(assign["projectId"])
        projectless_ids = set(gs.get("projectless-thread-ids") or [])

    if state_db and state_db.is_file():
        con = ro_connect(state_db)
        try:
            for pid, name, meta_json in con.execute(
                "SELECT id, name, metadata FROM projects"
            ).fetchall():
                if name:
                    id_to_name[pid] = name
                if meta_json:
                    try:
                        meta = json.loads(meta_json)
                        local_pid = meta.get("codex.localProjectId")
                        if local_pid and name:
                            id_to_name[str(local_pid)] = name
                        backing = meta.get("codex.chatGptBacking")
                        if isinstance(backing, str):
                            b_obj = json.loads(backing)
                            if b_obj.get("projectId") and name:
                                id_to_name[str(b_obj["projectId"])] = name
                    except Exception:
                        pass
        finally:
            con.close()

    return id_to_name, thread_to_pid, projectless_ids


CODEX_AGENT_COMM_TOOLS = {"spawn_agent", "send_message", "followup_task", "interrupt_agent"}
CODEX_CUA_RE = re.compile(r"\bcua\.([A-Za-z0-9_]+)\s*\(")


def _compact_one_line(text: str, max_len: int) -> str:
    s = WHITESPACE_RE.sub(" ", text or "").strip()
    if len(s) > max_len:
        return s[:max_len].rstrip() + "..."
    return s


def summarize_codex_tool(name: str, args_str: str) -> str:
    """Unwrap selected Codex wrapper tools while leaving sleep/wait tools intact."""
    if name == "exec":
        counts: dict[str, int] = {}
        for m in CODEX_EXEC_TOOL_RE.finditer(args_str or ""):
            tname = m.group(1)
            counts[tname] = counts.get(tname, 0) + 1
        if counts:
            items = [f"{k} (x{v})" if v > 1 else k for k, v in counts.items()]
            return f"exec -> {', '.join(items)}"
        if "ALL_TOOLS" in (args_str or ""):
            return "exec -> ALL_TOOLS"
        return "exec"

    if name == "js":
        try:
            obj = json.loads(args_str)
            if isinstance(obj, dict):
                title = obj.get("title")
                if isinstance(title, str) and title.strip():
                    return f"js -> {_compact_one_line(title, 60)}"
                code = str(obj.get("code") or "")
                methods = list(dict.fromkeys(CODEX_CUA_RE.findall(code)))
                if methods:
                    return f"js -> cua.{', cua.'.join(methods)}"
        except Exception:
            pass
        return "js"

    if name in CODEX_AGENT_COMM_TOOLS:
        try:
            obj = json.loads(args_str)
            if isinstance(obj, dict):
                target = obj.get("task_name") or obj.get("target")
                if isinstance(target, str) and target.strip():
                    return f"{name} -> {_compact_one_line(target, 50)}"
        except Exception:
            pass
        return name

    if name == "request_user_input_async":
        try:
            obj = json.loads(args_str)
            if isinstance(obj, dict):
                qs = obj.get("questions")
                if isinstance(qs, list) and qs and isinstance(qs[0], dict):
                    q_title = qs[0].get("title")
                    if isinstance(q_title, str) and q_title.strip():
                        return f"{name} -> {_compact_one_line(q_title, 50)}"
        except Exception:
            pass
        return name

    return name


def parse_codex_rollout(path: Path) -> tuple[str, list[Turn]]:
    turns: list[Turn] = []
    model = ""
    pending_assistant: Turn | None = None
    call_map: dict[str, ToolInvocation] = {}

    def flush_assistant() -> None:
        nonlocal pending_assistant
        if pending_assistant is not None:
            if (
                pending_assistant.content.strip()
                or pending_assistant.thinking.strip()
                or pending_assistant.tool_calls
            ):
                turns.append(pending_assistant)
            pending_assistant = None

    def ensure_assistant(ts: dt.datetime | None) -> Turn:
        nonlocal pending_assistant
        if pending_assistant is None:
            pending_assistant = Turn(role="assistant", timestamp=ts)
        return pending_assistant

    for raw_line in iter_rollout_lines(path):
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        ts = parse_timestamp(obj.get("timestamp"))
        typ = obj.get("type")
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            continue

        if typ == "turn_context" and not model and payload.get("model"):
            model = str(payload["model"])
            continue

        if typ != "response_item":
            continue

        ptype = payload.get("type")
        if ptype == "message":
            role = payload.get("role")
            parts = []
            for c in payload.get("content") or []:
                if isinstance(c, dict) and c.get("text"):
                    parts.append(str(c["text"]))
            text = "\n".join(parts).strip()
            if not text:
                continue
            if role == "user":
                if any(text.startswith(pfx) for pfx in CODEX_INJECTED_PREFIXES):
                    continue
                flush_assistant()
                turns.append(Turn(role="user", timestamp=ts, content=text))
            elif role == "assistant":
                a = ensure_assistant(ts)
                a.content = f"{a.content}\n\n{text}".strip()
        elif ptype == "reasoning":
            # Only extract plaintext summary; never dump encrypted_content ciphertext
            summaries = []
            for s in payload.get("summary") or []:
                if isinstance(s, dict) and s.get("text"):
                    summaries.append(str(s["text"]))
                elif isinstance(s, str):
                    summaries.append(s)
            sum_text = "\n".join(summaries).strip()
            if sum_text:
                a = ensure_assistant(ts)
                a.thinking = f"{a.thinking}\n\n{sum_text}".strip()
        elif ptype in ("function_call", "custom_tool_call"):
            a = ensure_assistant(ts)
            name = str(payload.get("name") or ptype)
            args = payload.get("arguments") or payload.get("input") or ""
            if not isinstance(args, str):
                args = json.dumps(args, ensure_ascii=False, indent=2)
            display_name = summarize_codex_tool(name, args)
            inv = ToolInvocation(name=display_name, arguments=args)
            a.tool_calls.append(inv)
            cid = payload.get("call_id")
            if cid:
                call_map[str(cid)] = inv
        elif ptype in ("function_call_output", "custom_tool_call_output"):
            out = payload.get("output") or ""
            if not isinstance(out, str):
                out = json.dumps(out, ensure_ascii=False, indent=2)
            cid = str(payload.get("call_id") or "")
            if cid and cid in call_map:
                call_map[cid].output = out
            elif out.strip():
                a = ensure_assistant(ts)
                a.tool_calls.append(ToolInvocation(name="tool_output", output=out))

    flush_assistant()
    return model, turns


def probe_codex(codex_dir: Path) -> tuple[dict[str, Any], list[NormalizedSession]]:
    state_db = find_latest_codex_state_db(codex_dir)
    id_to_name, thread_to_pid, projectless_ids = build_codex_project_maps(codex_dir, state_db)

    stats: dict[str, Any] = {
        "state_db": str(state_db) if state_db else "",
        "projects_loaded": id_to_name,
        "total_threads_in_state_db": 0,
        "excluded_guardian": 0,
        "excluded_thread_spawn": 0,
        "excluded_other_subagent": 0,
        "chatgpt_cloud_only_in_codex_db": 0,
        "missing_rollout_files": 0,
        "parsed_zst_count": 0,
        "parsed_jsonl_count": 0,
        "parsed_main_sessions": 0,
        "errors": [],
    }

    codex_db = codex_dir / "sqlite" / "codex.db"
    if codex_db.is_file():
        con_c = ro_connect(codex_db)
        try:
            stats["chatgpt_cloud_only_in_codex_db"] = con_c.execute(
                "SELECT COUNT(*) FROM local_thread_catalog WHERE source_kind='chatgpt'"
            ).fetchone()[0]
        finally:
            con_c.close()

    sessions: list[NormalizedSession] = []
    if not state_db or not state_db.is_file():
        return stats, sessions

    con = ro_connect(state_db)
    try:
        rows = con.execute(
            """
            SELECT id, rollout_path, created_at_ms, updated_at_ms, source, cwd,
                   title, name, model, project_id, attached_thread_parent_id
            FROM threads
            ORDER BY updated_at_ms DESC
            """
        ).fetchall()
    finally:
        con.close()

    stats["total_threads_in_state_db"] = len(rows)

    for (
        tid,
        rollout_path,
        created_ms,
        updated_ms,
        source,
        cwd,
        title,
        name,
        model,
        db_pid,
        parent_id,
    ) in rows:
        src_str = str(source or "")
        if src_str.startswith("{"):
            try:
                src_obj = json.loads(src_str)
                sub = src_obj.get("subagent")
                if isinstance(sub, dict):
                    if sub.get("other") == "guardian":
                        stats["excluded_guardian"] += 1
                    elif "thread_spawn" in sub:
                        stats["excluded_thread_spawn"] += 1
                    else:
                        stats["excluded_other_subagent"] += 1
                    continue
            except Exception:
                pass

        rpath: Path | None = None
        if rollout_path:
            cand = Path(rollout_path)
            if cand.is_file():
                rpath = cand
            else:
                zst_cand = Path(f"{rollout_path}.zst")
                if zst_cand.is_file():
                    rpath = zst_cand
        if rpath is None:
            stats["missing_rollout_files"] += 1
            continue

        try:
            rollout_model, turns = parse_codex_rollout(rpath)
            if rpath.suffix == ".zst":
                stats["parsed_zst_count"] += 1
            else:
                stats["parsed_jsonl_count"] += 1
        except Exception as exc:
            stats["errors"].append(f"{tid}: {exc}")
            continue

        pid = thread_to_pid.get(tid) or (db_pid or "")
        if tid in projectless_ids and tid not in thread_to_pid:
            pid = ""
        proj_name = id_to_name.get(pid, "") if pid else ""

        created_at = parse_timestamp(created_ms) or dt.datetime.now(LOCAL_TZ)
        updated_at = parse_timestamp(updated_ms) or created_at
        display_title = (name or title or "").strip() or tid[:8]

        sessions.append(
            NormalizedSession(
                agent="codex",
                source=src_str or "vscode",
                session_id=tid,
                parent_session_id=str(parent_id or ""),
                project=proj_name,
                project_id=pid if proj_name else "",
                cwd=cwd or "",
                title=display_title,
                created_at=created_at,
                updated_at=updated_at,
                model=model or rollout_model,
                turns=turns,
            )
        )

    stats["parsed_main_sessions"] = len(sessions)
    return stats, sessions


# ---------------------------------------------------------------------------
# 3. Hermes Agent Probe
# ---------------------------------------------------------------------------

def resolve_hermes_base_dir() -> Path:
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        cand = Path(local_app) / "hermes"
        if (cand / "state.db").is_file():
            return cand
    return Path.home() / ".hermes"


def load_hermes_projects(hermes_dir: Path) -> list[tuple[str, str, str]]:
    """Return list of (normalized_folder_path, project_id, project_name) sorted longest-first."""
    pdb = hermes_dir / "projects.db"
    if not pdb.is_file():
        return []
    con = ro_connect(pdb)
    try:
        rows = con.execute(
            """
            SELECT pf.path, p.id, p.name
            FROM project_folders pf
            JOIN projects p ON p.id = pf.project_id
            WHERE p.archived = 0
            """
        ).fetchall()
    finally:
        con.close()
    items = [(norm_win_path(path), pid, name) for path, pid, name in rows if path]
    items.sort(key=lambda x: len(x[0]), reverse=True)
    return items


def match_hermes_project(cwd: str, folder_map: list[tuple[str, str, str]]) -> tuple[str, str]:
    ncwd = norm_win_path(cwd)
    if not ncwd:
        return "", ""
    for fpath, pid, pname in folder_map:
        if ncwd == fpath or ncwd.startswith(fpath + os.sep):
            return pname, pid
    return "", ""


def probe_hermes(hermes_dir: Path) -> tuple[dict[str, Any], list[NormalizedSession]]:
    folder_map = load_hermes_projects(hermes_dir)
    sdb = hermes_dir / "state.db"
    stats: dict[str, Any] = {
        "projects_loaded": {pid: pname for _, pid, pname in folder_map},
        "total_sessions": 0,
        "excluded_by_source": {},
        "kept_by_source": {},
        "matched_project_counts": {},
        "parsed_main_sessions": 0,
    }
    sessions: list[NormalizedSession] = []
    if not sdb.is_file():
        return stats, sessions

    con = ro_connect(sdb)
    try:
        sess_rows = con.execute(
            """
            SELECT id, source, title, cwd, model, parent_session_id,
                   started_at, ended_at, last_activity_at, hidden
            FROM sessions
            ORDER BY COALESCE(last_activity_at, ended_at, started_at) DESC
            """
        ).fetchall()

        stats["total_sessions"] = len(sess_rows)

        for sid, src, title, cwd, model, parent_sid, started_at, ended_at, last_act, hidden in sess_rows:
            raw_src = (src or "unknown").lower()
            if raw_src in HERMES_EXCLUDED_SOURCES:
                stats["excluded_by_source"][raw_src] = stats["excluded_by_source"].get(raw_src, 0) + 1
                continue

            norm_src = HERMES_SOURCE_ALIASES.get(raw_src, raw_src)
            stats["kept_by_source"][norm_src] = stats["kept_by_source"].get(norm_src, 0) + 1

            msg_rows = con.execute(
                """
                SELECT role, content, tool_calls, tool_name, reasoning, reasoning_content, timestamp
                FROM messages
                WHERE session_id = ?
                ORDER BY COALESCE(display_order, id) ASC, id ASC
                """,
                (sid,),
            ).fetchall()

            turns: list[Turn] = []
            pending_assistant: Turn | None = None
            tool_queue: list[ToolInvocation] = []
            last_msg_ts: dt.datetime | None = None

            def flush_assistant() -> None:
                nonlocal pending_assistant, tool_queue
                if pending_assistant is not None:
                    if (
                        pending_assistant.content.strip()
                        or pending_assistant.thinking.strip()
                        or pending_assistant.tool_calls
                    ):
                        turns.append(pending_assistant)
                    pending_assistant = None
                    tool_queue = []

            for role, content, tc_json, tool_name, reasoning, reasoning_content, msg_ts in msg_rows:
                ts = parse_timestamp(msg_ts)
                if ts is not None:
                    last_msg_ts = ts
                if role == "session_meta":
                    continue
                if role == "user":
                    flush_assistant()
                    turns.append(Turn(role="user", timestamp=ts, content=content or ""))
                elif role == "assistant":
                    if pending_assistant is None:
                        pending_assistant = Turn(role="assistant", timestamp=ts)
                    think = (reasoning_content or reasoning or "").strip()
                    if think:
                        pending_assistant.thinking = (
                            f"{pending_assistant.thinking}\n\n{think}".strip()
                        )
                    if tc_json:
                        try:
                            tc_list = json.loads(tc_json)
                            if isinstance(tc_list, list):
                                for tc in tc_list:
                                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                                    tname = fn.get("name") or tc.get("name") or "tool"
                                    targs = fn.get("arguments") or tc.get("arguments") or ""
                                    if not isinstance(targs, str):
                                        targs = json.dumps(targs, ensure_ascii=False, indent=2)
                                    inv = ToolInvocation(name=str(tname), arguments=targs)
                                    pending_assistant.tool_calls.append(inv)
                                    tool_queue.append(inv)
                        except Exception:
                            pass
                    if content and content.strip():
                        pending_assistant.content = (
                            f"{pending_assistant.content}\n\n{content.strip()}".strip()
                        )
                elif role == "tool":
                    if pending_assistant is None:
                        pending_assistant = Turn(role="assistant", timestamp=ts)
                    out_txt = content or ""
                    matched = False
                    for inv in tool_queue:
                        if not inv.output:
                            inv.output = out_txt
                            matched = True
                            break
                    if not matched:
                        pending_assistant.tool_calls.append(
                            ToolInvocation(name=str(tool_name or "tool"), output=out_txt)
                        )

            flush_assistant()
            if not turns:
                continue

            proj_name, pid = match_hermes_project(cwd or "", folder_map)
            if proj_name:
                stats["matched_project_counts"][proj_name] = (
                    stats["matched_project_counts"].get(proj_name, 0) + 1
                )

            created_at = parse_timestamp(started_at) or last_msg_ts or dt.datetime.now(LOCAL_TZ)
            updated_at = (
                parse_timestamp(last_act)
                or parse_timestamp(ended_at)
                or last_msg_ts
                or created_at
            )

            sessions.append(
                NormalizedSession(
                    agent="hermes",
                    source=norm_src,
                    session_id=sid,
                    parent_session_id=str(parent_sid or ""),
                    project=proj_name,
                    project_id=pid,
                    cwd=cwd or "",
                    title=(title or "").strip() or sid,
                    created_at=created_at,
                    updated_at=updated_at,
                    model=str(model or ""),
                    turns=turns,
                )
            )
    finally:
        con.close()

    stats["parsed_main_sessions"] = len(sessions)
    return stats, sessions


# ---------------------------------------------------------------------------
# Sampling & Index Generation
# ---------------------------------------------------------------------------

def pick_representative_samples(sessions: list[NormalizedSession], limit: int = 3) -> list[NormalizedSession]:
    """Pick up to `limit` representative sessions: project + tools/thinking, projectless, complex."""
    picked: list[NormalizedSession] = []
    seen_ids: set[str] = set()

    def add_first(pred) -> None:
        for s in sessions:
            if s.session_id in seen_ids or s.message_count < 2:
                continue
            if pred(s):
                picked.append(s)
                seen_ids.add(s.session_id)
                return

    has_tools = lambda s: any(t.tool_calls for t in s.turns)
    has_think = lambda s: any(t.thinking for t in s.turns)

    add_first(lambda s: bool(s.project) and (has_tools(s) or has_think(s)))
    add_first(lambda s: bool(s.project))
    add_first(lambda s: not s.project and (has_tools(s) or has_think(s)))
    add_first(lambda s: not s.project)
    for s in sessions:
        if len(picked) >= limit:
            break
        if s.session_id not in seen_ids and s.message_count >= 2:
            picked.append(s)
            seen_ids.add(s.session_id)
    return picked[:limit]


def export_samples(
    out_root: Path,
    machine: str,
    all_samples: list[NormalizedSession],
    detail: str = "compact",
) -> tuple[list[dict[str, Any]], Path, Path]:
    machine_dir = out_root / machine
    machine_dir.mkdir(parents=True, exist_ok=True)
    # Remove stale sample markdown files cleanly without failing if a folder is open in Explorer
    for old_md in machine_dir.rglob("*.md"):
        if old_md.name != "INDEX.md":
            try:
                old_md.unlink()
            except OSError:
                pass

    synced_at = dt.datetime.now(LOCAL_TZ)
    catalog_records: list[dict[str, Any]] = []

    for sess in sorted(all_samples, key=lambda x: x.updated_at, reverse=True):
        rel = build_rel_path(machine, sess)
        full_path = out_root / rel
        full_path.parent.mkdir(parents=True, exist_ok=True)
        md_text, msg_count = render_markdown(machine, sess, synced_at, detail=detail)
        full_path.write_text(md_text, encoding="utf-8")

        rel_inside_machine = rel.relative_to(machine).as_posix()
        catalog_records.append(
            {
                "date": sess.created_at.strftime("%Y-%m-%d"),
                "created_at": fmt_iso(sess.created_at),
                "updated_at": fmt_iso(sess.updated_at),
                "machine": machine,
                "agent": sess.agent,
                "source": sess.source,
                "project": sess.project,
                "title": sess.title,
                "session_id": sess.session_id,
                "parent_session_id": sess.parent_session_id,
                "message_count": msg_count,
                "rel_path": rel_inside_machine,
                "full_path": str(full_path),
            }
        )

    catalog_path = machine_dir / "CATALOG.jsonl"
    with catalog_path.open("w", encoding="utf-8") as cf:
        for rec in catalog_records:
            row = {k: v for k, v in rec.items() if k != "full_path"}
            cf.write(json.dumps(row, ensure_ascii=False) + "\n")

    index_path = machine_dir / "INDEX.md"
    idx_lines = [
        f"# 会话归档索引 ({machine})",
        "",
        f"生成时间：{fmt_iso(synced_at)}（共 {len(catalog_records)} 条抽样会话，模式：`{detail}`）",
        "",
        "| 日期 | 智能体 | 来源 | 项目 | 标题 | 轮次 | 更新时间 | 相对路径 |",
        "| :--- | :--- | :--- | :--- | :--- | ---: | :--- | :--- |",
    ]
    for rec in catalog_records:
        proj = rec["project"] or "（无项目）"
        title = rec["title"].replace("|", "\\|")
        idx_lines.append(
            f"| {rec['date']} | {rec['agent']} | {rec['source']} | {proj} | "
            f"{title} | {rec['message_count']} | {rec['updated_at']} | `{rec['rel_path']}` |"
        )
    index_path.write_text("\n".join(idx_lines) + "\n", encoding="utf-8")
    return catalog_records, catalog_path, index_path


def export_single_session(
    all_sessions: list[NormalizedSession],
    session_query: str,
    machine: str,
    out_dir: Path,
    out_file: str | None,
    detail: str,
) -> dict[str, Any]:
    matches = [
        s for s in all_sessions
        if s.session_id == session_query or s.session_id.startswith(session_query)
    ]
    if not matches:
        raise SystemExit(f"未找到匹配的会话 ID 或前缀: {session_query}")
    if len(matches) > 1:
        ids = ", ".join(f"{m.agent}:{m.session_id}" for m in matches[:5])
        raise SystemExit(f"匹配到多个会话，请提供更长前缀: {ids}")

    sess = matches[0]
    synced_at = dt.datetime.now(LOCAL_TZ)
    md_text, msg_count = render_markdown(machine, sess, synced_at, detail=detail)
    target = Path(out_file) if out_file else (out_dir / f"manual_{detail}_{short_session_id(sess.session_id)}.md")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(md_text, encoding="utf-8")
    return {
        "mode": "single_session_export",
        "detail": detail,
        "agent": sess.agent,
        "session_id": sess.session_id,
        "title": sess.title,
        "message_count": msg_count,
        "output_path": str(target),
        "bytes": len(md_text.encode("utf-8")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 1 read-only multi-agent probe")
    parser.add_argument("--machine", default=socket.gethostname(), help="Machine directory name")
    parser.add_argument(
        "--out-dir",
        default=str(Path(__file__).resolve().parent.parent / "samples"),
        help="Local gitignored sample export directory",
    )
    parser.add_argument(
        "--detail",
        choices=("compact", "full"),
        default="compact",
        help="Markdown detail level: compact (default) omits thinking and tool payloads; full keeps everything",
    )
    parser.add_argument(
        "--session",
        default=None,
        help="Optional session ID (or prefix) for manual single-session export",
    )
    parser.add_argument(
        "--out-file",
        default=None,
        help="Optional output file path when used with --session",
    )
    args = parser.parse_args()

    home = Path.home()
    ag_stats, ag_sessions = probe_antigravity(home / ".gemini")
    cx_stats, cx_sessions = probe_codex(home / ".codex")
    hm_stats, hm_sessions = probe_hermes(resolve_hermes_base_dir())

    if args.session:
        result = export_single_session(
            ag_sessions + cx_sessions + hm_sessions,
            args.session,
            args.machine,
            Path(args.out_dir),
            args.out_file,
            args.detail,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    samples = (
        pick_representative_samples(ag_sessions, 3)
        + pick_representative_samples(cx_sessions, 3)
        + pick_representative_samples(hm_sessions, 3)
    )
    records, catalog_path, index_path = export_samples(
        Path(args.out_dir), args.machine, samples, detail=args.detail
    )

    report = {
        "machine": args.machine,
        "detail": args.detail,
        "antigravity": ag_stats,
        "codex": cx_stats,
        "hermes": hm_stats,
        "exported_sample_count": len(records),
        "catalog_path": str(catalog_path),
        "index_path": str(index_path),
        "exported_samples": records,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
