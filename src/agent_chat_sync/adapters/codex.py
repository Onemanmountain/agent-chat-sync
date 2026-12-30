"""OpenAI Codex read-only session adapter."""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

from ..models import NormalizedSession, SessionMeta, ToolInvocation, Turn
from ..utils import (
    LOCAL_TZ,
    compact_one_line,
    iter_rollout_lines,
    parse_timestamp,
    ro_connect,
)
from .base import BaseAdapter

CODEX_INJECTED_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<permissions",
    "<INSTRUCTIONS>",
    "<external_codex_apps_open_page>",
    "<recommended_plugins>",
    "<codex_internal_context",
    "<heartbeat>",
    "<in-app-browser-context",
    "<turn_aborted>",
)
CODEX_EXEC_TOOL_RE = re.compile(r"\btools\.([A-Za-z0-9_]+)\s*\(")
CODEX_CUA_RE = re.compile(r"\bcua\.([A-Za-z0-9_]+)\s*\(")
CODEX_AGENT_COMM_TOOLS = {"spawn_agent", "send_message", "followup_task", "interrupt_agent"}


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
                    return f"js -> {compact_one_line(title, 60)}"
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
                    return f"{name} -> {compact_one_line(target, 50)}"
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
                        return f"{name} -> {compact_one_line(q_title, 50)}"
        except Exception:
            pass
        return name

    return name


def _is_subagent_source(src_str: str) -> bool:
    if not src_str.startswith("{"):
        return False
    try:
        src_obj = json.loads(src_str)
        return isinstance(src_obj.get("subagent"), dict)
    except Exception:
        return False


class CodexAdapter(BaseAdapter):
    """Read-only adapter for `~/.codex` (`state_*.sqlite` + `.codex-global-state.sqlite`/`.json`)."""

    name = "codex"
    _GLOBAL_STATE_KEYS = (
        "local-projects",
        "thread-project-assignments",
        "projectless-thread-ids",
        "app-server-project-id-by-legacy-project-id-by-host",
    )

    def __init__(self, codex_dir: Path | None = None) -> None:
        self.codex_dir = codex_dir or (Path.home() / ".codex")

    def _find_latest_state_db(self) -> Path | None:
        candidates: list[tuple[int, Path]] = []
        if not self.codex_dir.is_dir():
            return None
        for fp in self.codex_dir.glob("state_*.sqlite"):
            m = re.match(r"state_(\d+)\.sqlite$", fp.name)
            if m:
                candidates.append((int(m.group(1)), fp))
        if not candidates:
            return None
        candidates.sort(key=lambda x: x[0], reverse=True)
        return candidates[0][1]

    def _load_global_state(self) -> dict[str, Any]:
        """Load Codex global state, preferring `.codex-global-state.sqlite` over legacy `.json`."""
        gs_db = self.codex_dir / ".codex-global-state.sqlite"
        if gs_db.is_file():
            con = None
            try:
                con = ro_connect(gs_db)
                placeholders = ", ".join("?" for _ in self._GLOBAL_STATE_KEYS)
                rows = con.execute(
                    f"SELECT key, value FROM settings WHERE scope = 'global' AND key IN ({placeholders})",
                    self._GLOBAL_STATE_KEYS,
                ).fetchall()
                if rows:
                    gs: dict[str, Any] = {}
                    for k, raw_val in rows:
                        if isinstance(raw_val, str):
                            try:
                                gs[str(k)] = json.loads(raw_val)
                            except json.JSONDecodeError:
                                gs[str(k)] = raw_val
                        else:
                            gs[str(k)] = raw_val
                    return gs
            except Exception:
                pass
            finally:
                if con is not None:
                    con.close()

        gs_path = self.codex_dir / ".codex-global-state.json"
        if gs_path.is_file():
            try:
                data = json.loads(gs_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {}

    def _build_project_maps(
        self, state_db: Path | None
    ) -> tuple[dict[str, str], dict[str, str], set[str]]:
        id_to_name: dict[str, str] = {}
        thread_to_pid: dict[str, str] = {}
        projectless_ids: set[str] = set()
        legacy_to_app: dict[str, str] = {}

        gs = self._load_global_state()
        for pid, pinfo in (gs.get("local-projects") or {}).items():
            if isinstance(pinfo, dict) and pinfo.get("name"):
                id_to_name[str(pid)] = str(pinfo["name"])
        for tid, assign in (gs.get("thread-project-assignments") or {}).items():
            if isinstance(assign, dict) and assign.get("projectId"):
                thread_to_pid[str(tid)] = str(assign["projectId"])
        projectless_ids = {str(x) for x in (gs.get("projectless-thread-ids") or [])}
        for host_map in (gs.get("app-server-project-id-by-legacy-project-id-by-host") or {}).values():
            if isinstance(host_map, dict):
                for legacy_pid, app_pid in host_map.items():
                    if legacy_pid and app_pid:
                        legacy_to_app[str(legacy_pid)] = str(app_pid)

        db_id_to_name: dict[str, str] = {}
        if state_db and state_db.is_file():
            con = ro_connect(state_db)
            try:
                for pid, name, meta_json in con.execute(
                    "SELECT id, name, metadata FROM projects"
                ).fetchall():
                    if name:
                        id_to_name[str(pid)] = str(name)
                        db_id_to_name[str(pid)] = str(name)
                    if meta_json:
                        try:
                            meta = json.loads(meta_json)
                            local_pid = meta.get("codex.localProjectId")
                            if local_pid and name:
                                id_to_name[str(local_pid)] = str(name)
                            backing = meta.get("codex.chatGptBacking")
                            if isinstance(backing, str):
                                b_obj = json.loads(backing)
                                if b_obj.get("projectId") and name:
                                    id_to_name[str(b_obj["projectId"])] = str(name)
                        except Exception:
                            pass
            finally:
                con.close()

        for legacy_pid, app_pid in legacy_to_app.items():
            if app_pid in db_id_to_name:
                id_to_name[legacy_pid] = db_id_to_name[app_pid]
            elif legacy_pid in id_to_name and app_pid not in id_to_name:
                id_to_name[app_pid] = id_to_name[legacy_pid]

        return id_to_name, thread_to_pid, projectless_ids

    @staticmethod
    def _resolve_rollout_path(rollout_path: str | None) -> Path | None:
        if not rollout_path:
            return None
        cand = Path(rollout_path)
        if cand.is_file():
            return cand
        zst_cand = Path(f"{rollout_path}.zst")
        if zst_cand.is_file():
            return zst_cand
        return None

    def list_sessions(self) -> list[SessionMeta]:
        state_db = self._find_latest_state_db()
        if not state_db or not state_db.is_file():
            return []

        id_to_name, thread_to_pid, projectless_ids = self._build_project_maps(state_db)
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

        items: list[SessionMeta] = []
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
            if _is_subagent_source(src_str):
                continue
            rpath = self._resolve_rollout_path(rollout_path)
            if rpath is None:
                continue

            if db_pid and str(db_pid) in id_to_name:
                pid = str(db_pid)
            else:
                pid = thread_to_pid.get(tid) or (str(db_pid) if db_pid else "")
                if tid in projectless_ids and tid not in thread_to_pid:
                    pid = ""
            proj_name = id_to_name.get(pid, "") if pid else ""

            created_at = parse_timestamp(created_ms) or dt.datetime.now(LOCAL_TZ)
            updated_at = parse_timestamp(updated_ms) or created_at
            display_title = (name or title or "").strip() or tid[:8]

            items.append(
                SessionMeta(
                    agent=self.name,
                    source=src_str or "vscode",
                    session_id=tid,
                    parent_session_id=str(parent_id or ""),
                    project=proj_name,
                    project_id=pid if proj_name else "",
                    cwd=cwd or "",
                    title=display_title,
                    created_at=created_at,
                    updated_at=updated_at,
                    model=str(model or ""),
                    locator=str(rpath),
                )
            )
        return items

    def load_session(self, meta: SessionMeta) -> NormalizedSession | None:
        path = Path(meta.locator)
        if not path.is_file():
            return None

        turns: list[Turn] = []
        model = meta.model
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
                pending_assistant = Turn(role="assistant", timestamp=ts, end_timestamp=ts)
            elif ts is not None:
                if pending_assistant.timestamp is None:
                    pending_assistant.timestamp = ts
                if pending_assistant.end_timestamp is None or ts > pending_assistant.end_timestamp:
                    pending_assistant.end_timestamp = ts
            return pending_assistant

        for raw_line in iter_rollout_lines(path):
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                obj: dict[str, Any] = json.loads(raw_line)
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
                parts = [
                    str(c["text"])
                    for c in (payload.get("content") or [])
                    if isinstance(c, dict) and c.get("text")
                ]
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
                inv = ToolInvocation(name=summarize_codex_tool(name, args), arguments=args)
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
                    if pending_assistant is not None:
                        ensure_assistant(ts)
                elif out.strip():
                    a = ensure_assistant(ts)
                    a.tool_calls.append(ToolInvocation(name="tool_output", output=out))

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
            created_at=meta.created_at,
            updated_at=meta.updated_at,
            model=model,
            locator=meta.locator,
        )
        return NormalizedSession(meta=meta_copy, turns=turns)
