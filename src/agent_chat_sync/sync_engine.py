"""Core incremental synchronization engine."""

from __future__ import annotations

import datetime as dt
import hashlib
import time
from pathlib import Path
from typing import Iterable

from .adapters import create_default_adapters
from .adapters.base import BaseAdapter
from .catalog import write_catalog_and_index
from .config import SyncConfig
from .models import SessionMeta, SyncStats
from .renderer import RENDERER_VERSION, build_rel_path, render_markdown
from .state import SyncStateStore
from .utils import LOCAL_TZ, atomic_write_text, fmt_iso, short_session_id


def _remove_file_and_empty_project_dir(
    machine_dir: Path, rel_path: str, agent: str
) -> bool:
    """Remove an outdated Markdown file and prune its project subdir if empty."""
    if not rel_path:
        return False
    old_file = machine_dir / rel_path
    removed = False
    if old_file.is_file():
        old_file.unlink()
        removed = True
    agent_dir = (machine_dir / agent).resolve()
    parent_dir = old_file.parent.resolve()
    if parent_dir != agent_dir and agent_dir in parent_dir.parents:
        try:
            if parent_dir.is_dir() and not any(parent_dir.iterdir()):
                parent_dir.rmdir()
        except OSError:
            pass
    return removed


class SyncEngine:
    """Incremental, idle-guarded, atomic multi-agent Markdown sync orchestrator."""

    def __init__(
        self,
        config: SyncConfig,
        adapters: Iterable[BaseAdapter] | None = None,
    ) -> None:
        self.config = config
        self.adapters = (
            list(adapters)
            if adapters is not None
            else create_default_adapters(
                enabled=config.enabled_agents,
                gemini_dir=config.gemini_dir,
                codex_dir=config.codex_dir,
                hermes_dir=config.hermes_dir,
            )
        )

    def _is_unchanged(
        self,
        prev: dict | None,
        meta: SessionMeta,
        expected_rel: str,
        machine_dir: Path,
    ) -> bool:
        if prev is None:
            return False
        if prev.get("detail") != self.config.detail:
            return False
        if prev.get("renderer_version") != RENDERER_VERSION:
            return False
        if prev.get("updated_at") != fmt_iso(meta.updated_at):
            return False
        if prev.get("project") != meta.project or prev.get("title") != meta.title:
            return False
        if prev.get("source") != meta.source:
            return False
        if prev.get("empty"):
            return True
        if prev.get("rel_path") != expected_rel:
            return False
        return (machine_dir / expected_rel).is_file()

    def _sync_single_meta(
        self,
        adapter: BaseAdapter,
        meta: SessionMeta,
        machine_dir: Path,
        state: SyncStateStore,
        stats: SyncStats,
        astats: dict[str, int],
        run_now: dt.datetime,
        ignore_idle: bool,
    ) -> bool:
        idle_sec = (run_now - meta.updated_at).total_seconds()
        if not ignore_idle and idle_sec < self.config.idle_seconds:
            stats.skipped_active += 1
            astats["skipped_active"] += 1
            return False

        expected_rel = build_rel_path(meta).as_posix()
        prev = state.get(meta.state_key)
        if self._is_unchanged(prev, meta, expected_rel, machine_dir):
            stats.skipped_unchanged += 1
            astats["skipped_unchanged"] += 1
            return False

        try:
            sess = adapter.load_session(meta)
        except Exception as exc:
            stats.errors.append(f"{meta.state_key}.load: {exc}")
            return False

        if sess is None:
            stats.skipped_empty += 1
            astats["skipped_empty"] += 1
            return False

        md_text, msg_count = render_markdown(
            self.config.machine, sess, run_now, detail=self.config.detail
        )
        if msg_count == 0:
            if prev and prev.get("rel_path"):
                if _remove_file_and_empty_project_dir(
                    machine_dir, str(prev["rel_path"]), meta.agent
                ):
                    stats.removed += 1
                    astats["removed"] += 1
            state.set(
                meta.state_key,
                {
                    "agent": meta.agent,
                    "source": meta.source,
                    "session_id": meta.session_id,
                    "parent_session_id": meta.parent_session_id,
                    "project": meta.project,
                    "project_id": meta.project_id,
                    "title": meta.title,
                    "date": sess.meta.created_at.strftime("%Y-%m-%d"),
                    "created_at": fmt_iso(sess.meta.created_at),
                    "updated_at": fmt_iso(sess.meta.updated_at),
                    "synced_at": fmt_iso(run_now),
                    "message_count": 0,
                    "rel_path": "",
                    "detail": self.config.detail,
                    "renderer_version": RENDERER_VERSION,
                    "empty": True,
                    "content_sha256": "",
                },
            )
            stats.skipped_empty += 1
            astats["skipped_empty"] += 1
            return True

        final_rel = build_rel_path(sess.meta).as_posix()
        target_file = machine_dir / final_rel
        atomic_write_text(target_file, md_text)

        prev_rel = str(prev.get("rel_path") or "") if prev else ""
        if prev and not prev.get("empty"):
            stats.exported_updated += 1
            astats["exported_updated"] += 1
            action = "updated"
            if prev_rel and prev_rel != final_rel:
                if _remove_file_and_empty_project_dir(
                    machine_dir, prev_rel, meta.agent
                ):
                    stats.moved += 1
                    astats["moved"] += 1
        else:
            stats.exported_new += 1
            astats["exported_new"] += 1
            action = "new"

        stats.synced_sessions.append(
            {
                "agent": sess.meta.agent,
                "session_id": sess.meta.session_id,
                "title": sess.meta.title,
                "rel_path": final_rel,
                "action": action,
            }
        )
        sha = hashlib.sha256(md_text.encode("utf-8")).hexdigest()
        state.set(
            meta.state_key,
            {
                "agent": sess.meta.agent,
                "source": sess.meta.source,
                "session_id": sess.meta.session_id,
                "parent_session_id": sess.meta.parent_session_id,
                "project": sess.meta.project,
                "project_id": sess.meta.project_id,
                "title": sess.meta.title,
                "date": sess.meta.created_at.strftime("%Y-%m-%d"),
                "created_at": fmt_iso(sess.meta.created_at),
                "updated_at": fmt_iso(sess.meta.updated_at),
                "synced_at": fmt_iso(run_now),
                "message_count": msg_count,
                "rel_path": final_rel,
                "detail": self.config.detail,
                "renderer_version": RENDERER_VERSION,
                "empty": False,
                "content_sha256": sha,
            },
        )
        return True

    def run(
        self,
        now: dt.datetime | None = None,
        session_filter: str | None = None,
        latest_only: bool = False,
    ) -> SyncStats:
        if session_filter and latest_only:
            raise ValueError("不能同时指定 --session 和 --latest")

        t0 = time.monotonic()
        run_now = (now or dt.datetime.now(LOCAL_TZ)).astimezone(LOCAL_TZ)
        machine_dir = self.config.sync_root / self.config.machine
        machine_dir.mkdir(parents=True, exist_ok=True)

        state = SyncStateStore(self.config.state_path)
        stats = SyncStats(machine=self.config.machine, detail=self.config.detail)
        dirty = False
        targeted = bool(session_filter or latest_only)

        if targeted:
            candidates: list[tuple[BaseAdapter, SessionMeta]] = []
            for adapter in self.adapters:
                stats.ensure_agent(adapter.name)
                try:
                    metas = adapter.list_sessions()
                except Exception as exc:
                    stats.errors.append(f"{adapter.name}.list_sessions: {exc}")
                    continue
                for meta in metas:
                    candidates.append((adapter, meta))

            if session_filter:
                q_low = session_filter.lower()
                matched = [
                    (adp, m)
                    for adp, m in candidates
                    if m.session_id == session_filter
                    or m.session_id.startswith(session_filter)
                    or short_session_id(m.session_id) == q_low
                ]
                if not matched:
                    raise ValueError(f"未找到匹配的会话 ID 或前缀: {session_filter}")
                if len(matched) > 1:
                    desc = ", ".join(f"{m.agent}:{m.session_id}" for _, m in matched[:5])
                    raise ValueError(f"匹配到多个会话，请提供更长前缀: {desc}")
                target_adapter, target_meta = matched[0]
            else:
                if not candidates:
                    raise ValueError("未发现任何可同步的会话")
                target_adapter, target_meta = max(
                    candidates,
                    key=lambda item: (
                        item[1].updated_at,
                        item[1].created_at,
                        item[1].session_id,
                    ),
                )

            astats = stats.ensure_agent(target_adapter.name)
            stats.discovered = 1
            astats["discovered"] = 1
            if self._sync_single_meta(
                target_adapter,
                target_meta,
                machine_dir,
                state,
                stats,
                astats,
                run_now,
                ignore_idle=True,
            ):
                dirty = True
            # Note: targeted mode intentionally skips `stale_keys` pruning so un-scanned sessions stay intact.
        else:
            for adapter in self.adapters:
                astats = stats.ensure_agent(adapter.name)
                try:
                    metas = adapter.list_sessions()
                except Exception as exc:
                    stats.errors.append(f"{adapter.name}.list_sessions: {exc}")
                    continue

                seen_keys: set[str] = set()
                for meta in metas:
                    seen_keys.add(meta.state_key)
                    stats.discovered += 1
                    astats["discovered"] += 1
                    if self._sync_single_meta(
                        adapter,
                        meta,
                        machine_dir,
                        state,
                        stats,
                        astats,
                        run_now,
                        ignore_idle=self.config.ignore_idle,
                    ):
                        dirty = True

                # Prune sessions that are no longer eligible (e.g. newly filtered subagents),
                # guarded by `len(metas) > 0` so an unexpected empty DB never wipes archives.
                if metas:
                    stale_keys = [
                        key
                        for key, rec in state.entries.items()
                        if rec.get("agent") == adapter.name and key not in seen_keys
                    ]
                    for key in stale_keys:
                        rec = state.entries[key]
                        old_rel = str(rec.get("rel_path") or "")
                        if old_rel and _remove_file_and_empty_project_dir(
                            machine_dir, old_rel, adapter.name
                        ):
                            stats.removed += 1
                            astats["removed"] += 1
                        state.delete(key)
                        dirty = True

        catalog_file = machine_dir / "CATALOG.jsonl"
        index_file = machine_dir / "INDEX.md"
        if dirty or not catalog_file.is_file() or not index_file.is_file():
            write_catalog_and_index(
                machine_dir,
                self.config.machine,
                state.entries,
                run_now,
                detail=self.config.detail,
            )
            state.save()
            stats.catalog_updated = True

        stats.duration_seconds = round(time.monotonic() - t0, 3)
        return stats
