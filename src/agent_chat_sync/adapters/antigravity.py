"""Google Antigravity read-only session adapter."""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

from ..models import NormalizedSession, SessionMeta, ToolInvocation, Turn
from ..utils import LOCAL_TZ, parse_timestamp, ro_connect
from .base import BaseAdapter

USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)


def _clean_user_input(raw_content: str) -> str:
    m = USER_REQUEST_RE.search(raw_content or "")
    if m:
        return m.group(1).strip()
    return (raw_content or "").strip()


def _peek_first_timestamp(log_path: Path) -> dt.datetime | None:
    """Read only the first few lines to extract exact session creation timestamp."""
    try:
        with log_path.open("r", encoding="utf-8", errors="replace") as f:
            for _ in range(5):
                line = f.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts = parse_timestamp(obj.get("created_at"))
                if ts is not None:
                    return ts
    except OSError:
        return None
    return None


class AntigravityAdapter(BaseAdapter):
    """Read-only adapter for `~/.gemini/antigravity` and `~/.gemini/config/projects`."""

    name = "antigravity"

    def __init__(self, gemini_dir: Path | None = None) -> None:
        self.gemini_dir = gemini_dir or (Path.home() / ".gemini")

    def _load_projects(self) -> dict[str, str]:
        projects: dict[str, str] = {}
        pdir = self.gemini_dir / "config" / "projects"
        if not pdir.is_dir():
            return projects
        for fp in sorted(pdir.glob("*.json")):
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
                pid = str(data.get("id") or fp.stem)
                if data.get("name"):
                    projects[pid] = str(data["name"])
            except Exception:
                continue
        return projects

    def list_sessions(self) -> list[SessionMeta]:
        db_path = self.gemini_dir / "antigravity" / "conversation_summaries.db"
        if not db_path.is_file():
            return []

        projects = self._load_projects()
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

        brain_dir = self.gemini_dir / "antigravity" / "brain"
        items: list[SessionMeta] = []
        for cid, title, last_mod, ws_uris, src, pid, parent_cid, last_user_t in rows:
            if parent_cid:
                continue
            logs_dir = brain_dir / cid / ".system_generated" / "logs"
            full_log = logs_dir / "transcript_full.jsonl"
            compact_log = logs_dir / "transcript.jsonl"
            if full_log.is_file():
                log_path = full_log
            elif compact_log.is_file():
                log_path = compact_log
            else:
                continue

            proj_name = ""
            norm_pid = ""
            if pid and pid not in ("outside-of-project", "default-cli-project"):
                norm_pid = str(pid)
                proj_name = projects.get(norm_pid, "")

            cwd = ""
            if ws_uris:
                try:
                    uris = json.loads(ws_uris)
                    if isinstance(uris, list) and uris:
                        cwd = str(uris[0])
                except Exception:
                    cwd = str(ws_uris)

            updated_at = parse_timestamp(last_mod) or dt.datetime.now(LOCAL_TZ)
            created_at = (
                _peek_first_timestamp(log_path)
                or parse_timestamp(last_user_t)
                or updated_at
            )

            items.append(
                SessionMeta(
                    agent=self.name,
                    source=str(src or "antigravity").lower(),
                    session_id=cid,
                    parent_session_id="",
                    project=proj_name,
                    project_id=norm_pid if proj_name else "",
                    cwd=cwd,
                    title=(title or "").strip() or cid[:8],
                    created_at=created_at,
                    updated_at=updated_at,
                    model="",
                    locator=str(log_path),
                )
            )
        return items

    def load_session(self, meta: SessionMeta) -> NormalizedSession | None:
        log_path = Path(meta.locator)
        if not log_path.is_file():
            return None

        turns: list[Turn] = []
        model = ""
        first_ts: dt.datetime | None = None
        last_ts: dt.datetime | None = None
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
                    obj: dict[str, Any] = json.loads(line)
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
                    turns.append(
                        Turn(role="user", timestamp=ts, content=_clean_user_input(obj.get("content", "")))
                    )
                elif src == "MODEL" and typ == "PLANNER_RESPONSE":
                    if not model and obj.get("model"):
                        model = str(obj["model"])
                    if current_assistant is None:
                        current_assistant = Turn(role="assistant", timestamp=ts, end_timestamp=ts)
                    elif ts is not None:
                        if current_assistant.timestamp is None:
                            current_assistant.timestamp = ts
                        if current_assistant.end_timestamp is None or ts > current_assistant.end_timestamp:
                            current_assistant.end_timestamp = ts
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
                        current_assistant = Turn(role="assistant", timestamp=ts, end_timestamp=ts)
                    elif ts is not None:
                        if current_assistant.timestamp is None:
                            current_assistant.timestamp = ts
                        if current_assistant.end_timestamp is None or ts > current_assistant.end_timestamp:
                            current_assistant.end_timestamp = ts
                    out_text = (obj.get("content") or "").strip()
                    if out_text:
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
        meta_copy = SessionMeta(
            agent=meta.agent,
            source=meta.source,
            session_id=meta.session_id,
            parent_session_id=meta.parent_session_id,
            project=meta.project,
            project_id=meta.project_id,
            cwd=meta.cwd,
            title=meta.title,
            created_at=first_ts or meta.created_at,
            updated_at=meta.updated_at or last_ts or meta.created_at,
            model=model or meta.model,
            locator=meta.locator,
        )
        return NormalizedSession(meta=meta_copy, turns=turns)
