"""Hermes Agent read-only session adapter."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

from ..models import NormalizedSession, SessionMeta, ToolInvocation, Turn
from ..utils import LOCAL_TZ, norm_win_path, parse_timestamp, ro_connect
from .base import BaseAdapter

HERMES_EXCLUDED_SOURCES = {"cron", "tool", "subagent", "oneshot"}
HERMES_SOURCE_ALIASES = {"desktop": "app", "local": "app", "gui": "app"}


def resolve_default_hermes_dir() -> Path:
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        cand = Path(local_app) / "hermes"
        if (cand / "state.db").is_file():
            return cand
    return Path.home() / ".hermes"


class HermesAdapter(BaseAdapter):
    """Read-only adapter for Hermes `state.db` and `projects.db`."""

    name = "hermes"

    def __init__(self, hermes_dir: Path | None = None) -> None:
        self.hermes_dir = hermes_dir or resolve_default_hermes_dir()

    def _load_project_folders(self) -> list[tuple[str, str, str]]:
        pdb = self.hermes_dir / "projects.db"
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

    @staticmethod
    def _match_project(cwd: str, folder_map: list[tuple[str, str, str]]) -> tuple[str, str]:
        ncwd = norm_win_path(cwd)
        if not ncwd:
            return "", ""
        for fpath, pid, pname in folder_map:
            if ncwd == fpath or ncwd.startswith(fpath + os.sep):
                return pname, pid
        return "", ""

    def list_sessions(self) -> list[SessionMeta]:
        sdb = self.hermes_dir / "state.db"
        if not sdb.is_file():
            return []

        folder_map = self._load_project_folders()
        con = ro_connect(sdb)
        try:
            rows = con.execute(
                """
                SELECT id, source, title, cwd, model, parent_session_id,
                       started_at, ended_at, last_activity_at, message_count
                FROM sessions
                ORDER BY COALESCE(last_activity_at, ended_at, started_at) DESC
                """
            ).fetchall()
        finally:
            con.close()

        items: list[SessionMeta] = []
        for (
            sid,
            src,
            title,
            cwd,
            model,
            parent_sid,
            started_at,
            ended_at,
            last_act,
            msg_count,
        ) in rows:
            raw_src = (src or "unknown").lower()
            if raw_src in HERMES_EXCLUDED_SOURCES:
                continue
            if parent_sid and str(parent_sid).strip():
                continue
            if title and str(title).strip().startswith("Subagent:"):
                continue
            if msg_count is not None and msg_count == 0:
                continue

            norm_src = HERMES_SOURCE_ALIASES.get(raw_src, raw_src)
            proj_name, pid = self._match_project(cwd or "", folder_map)
            created_at = parse_timestamp(started_at) or dt.datetime.now(LOCAL_TZ)
            updated_at = (
                parse_timestamp(last_act)
                or parse_timestamp(ended_at)
                or created_at
            )

            items.append(
                SessionMeta(
                    agent=self.name,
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
                    locator=str(sdb),
                )
            )
        return items

    def load_session(self, meta: SessionMeta) -> NormalizedSession | None:
        sdb = Path(meta.locator)
        if not sdb.is_file():
            return None

        con = ro_connect(sdb)
        try:
            msg_rows = con.execute(
                """
                SELECT role, content, tool_calls, tool_name, reasoning, reasoning_content, timestamp
                FROM messages
                WHERE session_id = ?
                ORDER BY COALESCE(display_order, id) ASC, id ASC
                """,
                (meta.session_id,),
            ).fetchall()
        finally:
            con.close()

        turns: list[Turn] = []
        pending_assistant: Turn | None = None
        tool_queue: list[ToolInvocation] = []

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
            if role == "session_meta":
                continue
            if role == "user":
                flush_assistant()
                turns.append(Turn(role="user", timestamp=ts, content=content or ""))
            elif role == "assistant":
                if pending_assistant is None:
                    pending_assistant = Turn(role="assistant", timestamp=ts, end_timestamp=ts)
                elif ts is not None:
                    if pending_assistant.timestamp is None:
                        pending_assistant.timestamp = ts
                    if pending_assistant.end_timestamp is None or ts > pending_assistant.end_timestamp:
                        pending_assistant.end_timestamp = ts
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
                    pending_assistant = Turn(role="assistant", timestamp=ts, end_timestamp=ts)
                elif ts is not None:
                    if pending_assistant.timestamp is None:
                        pending_assistant.timestamp = ts
                    if pending_assistant.end_timestamp is None or ts > pending_assistant.end_timestamp:
                        pending_assistant.end_timestamp = ts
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
        return NormalizedSession(meta=meta, turns=turns)
