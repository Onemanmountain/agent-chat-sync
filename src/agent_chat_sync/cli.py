"""Command-line interface for agent-chat-sync."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import socket
import sys
from dataclasses import asdict
from pathlib import Path

from .adapters import create_default_adapters
from .config import SyncConfig, default_state_path
from .renderer import render_markdown
from .state import SyncStateStore
from .sync_engine import SyncEngine
from .utils import LOCAL_TZ, atomic_write_text, short_session_id


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _cmd_sync(args: argparse.Namespace) -> int:
    if args.config:
        cfg = SyncConfig.from_json_file(Path(args.config))
        if args.machine:
            cfg.machine = args.machine
        if args.sync_root:
            cfg.sync_root = Path(args.sync_root)
        if args.state_file:
            cfg.state_path = Path(args.state_file)
        if args.idle_seconds is not None:
            cfg.idle_seconds = args.idle_seconds
        if args.ignore_idle:
            cfg.ignore_idle = True
        if args.detail:
            cfg.detail = args.detail
        if args.agents:
            cfg.enabled_agents = tuple(a.strip() for a in args.agents.split(",") if a.strip())
    else:
        if not args.sync_root:
            raise SystemExit("必须提供 --sync-root 或 --config")
        agents = (
            tuple(a.strip() for a in args.agents.split(",") if a.strip())
            if args.agents
            else ("antigravity", "codex", "hermes")
        )
        cfg = SyncConfig(
            machine=args.machine or socket.gethostname(),
            sync_root=Path(args.sync_root),
            state_path=Path(args.state_file) if args.state_file else default_state_path(),
            idle_seconds=1200 if args.idle_seconds is None else args.idle_seconds,
            detail=args.detail or "compact",
            enabled_agents=agents,
            ignore_idle=bool(args.ignore_idle),
        )

    engine = SyncEngine(cfg)
    try:
        stats = engine.run(
            session_filter=args.session,
            latest_only=bool(args.latest),
        )
    except ValueError as exc:
        raise SystemExit(str(exc))

    if args.json:
        print(json.dumps(asdict(stats), ensure_ascii=False, indent=2))
    else:
        print(
            f"[{stats.machine}] 发现={stats.discovered}, 新增={stats.exported_new}, "
            f"更新={stats.exported_updated}, 移动={stats.moved}, 活跃跳过={stats.skipped_active}, "
            f"未变跳过={stats.skipped_unchanged}, 耗时={stats.duration_seconds}s, "
            f"错误={len(stats.errors)}"
        )
        if args.session or args.latest:
            for item in stats.synced_sessions:
                print(
                    f"已同步会话({item['action']}): [{item['agent']}] {item['title']} -> {item['rel_path']}"
                )
        for err in stats.errors:
            print(f"ERROR: {err}", file=sys.stderr)
    return 1 if stats.errors else 0


def _cmd_export(args: argparse.Namespace) -> int:
    agents = (
        tuple(a.strip() for a in args.agents.split(",") if a.strip())
        if args.agents
        else ("antigravity", "codex", "hermes")
    )
    adapters = create_default_adapters(enabled=agents)
    q_low = args.session.lower()
    matches = []
    for adapter in adapters:
        for meta in adapter.list_sessions():
            if (
                meta.session_id == args.session
                or meta.session_id.startswith(args.session)
                or short_session_id(meta.session_id) == q_low
            ):
                matches.append((adapter, meta))

    if not matches:
        raise SystemExit(f"未找到匹配的会话 ID 或前缀: {args.session}")
    if len(matches) > 1:
        desc = ", ".join(f"{m.agent}:{m.session_id}" for _, m in matches[:5])
        raise SystemExit(f"匹配到多个会话，请提供更长前缀: {desc}")

    adapter, meta = matches[0]
    sess = adapter.load_session(meta)
    if sess is None:
        raise SystemExit(f"加载会话失败: {meta.state_key}")

    machine = args.machine or socket.gethostname()
    now = dt.datetime.now(LOCAL_TZ)
    md_text, msg_count = render_markdown(machine, sess, now, detail=args.detail)
    out_path = (
        Path(args.out_file)
        if args.out_file
        else Path(f"manual_{args.detail}_{short_session_id(meta.session_id)}.md")
    )
    atomic_write_text(out_path, md_text)
    print(
        json.dumps(
            {
                "agent": meta.agent,
                "session_id": meta.session_id,
                "title": meta.title,
                "detail": args.detail,
                "message_count": msg_count,
                "output_path": str(out_path.resolve()),
                "bytes": len(md_text.encode("utf-8")),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    state_path = Path(args.state_file) if args.state_file else default_state_path()
    store = SyncStateStore(state_path)
    counts: dict[str, int] = {}
    empty_count = 0
    for rec in store.entries.values():
        ag = str(rec.get("agent") or "unknown")
        counts[ag] = counts.get(ag, 0) + 1
        if rec.get("empty"):
            empty_count += 1
    print(
        json.dumps(
            {
                "state_file": str(state_path),
                "exists": state_path.is_file(),
                "total_tracked": len(store.entries),
                "empty_entries": empty_count,
                "by_agent": counts,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-chat-sync",
        description="Cross-machine incremental Markdown archiver for AI coding agents",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser("sync", help="Run incremental sync for enabled agents")
    p_sync.add_argument("--config", help="Path to JSON sync config file")
    p_sync.add_argument("--machine", help="Machine directory name (default: hostname)")
    p_sync.add_argument("--sync-root", help="Target sync root directory")
    p_sync.add_argument("--state-file", help="Path to local watermark state.json")
    p_sync.add_argument("--idle-seconds", type=int, default=None, help="Idle threshold in seconds (default: 1200)")
    p_sync.add_argument("--ignore-idle", action="store_true", help="Export active sessions immediately")
    p_sync.add_argument("--agents", help="Comma-separated agents (antigravity,codex,hermes)")
    p_sync.add_argument("--detail", choices=("compact", "full"), default=None, help="Markdown detail mode")
    target_grp = p_sync.add_mutually_exclusive_group()
    target_grp.add_argument(
        "--session",
        help="Immediately sync a single session by ID, prefix, or 8-char short ID (bypasses idle threshold)",
    )
    target_grp.add_argument(
        "--latest",
        action="store_true",
        help="Immediately sync only the most recently updated session across enabled agents (bypasses idle threshold)",
    )
    p_sync.add_argument("--json", action="store_true", help="Output stats as JSON")
    p_sync.set_defaults(func=_cmd_sync)

    p_exp = sub.add_parser("export", help="Manually export a single session by ID or prefix")
    p_exp.add_argument("--session", required=True, help="Session ID or prefix")
    p_exp.add_argument("--detail", choices=("compact", "full"), default="full", help="Detail mode (default: full)")
    p_exp.add_argument("--out-file", help="Destination Markdown file path")
    p_exp.add_argument("--machine", help="Machine name written to frontmatter")
    p_exp.add_argument("--agents", help="Comma-separated agents to search")
    p_exp.set_defaults(func=_cmd_export)

    p_st = sub.add_parser("status", help="Show local sync state summary")
    p_st.add_argument("--state-file", help="Path to local watermark state.json")
    p_st.set_defaults(func=_cmd_status)

    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
