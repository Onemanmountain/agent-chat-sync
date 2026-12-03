#!/usr/bin/env python3
"""Windowless background runner for scheduled agent-chat-sync execution.

Features:
- Automatically resolves the repository `src/` directory on sys.path.
- Enforces single-instance execution via non-blocking OS file lock.
- Writes rotating UTF-8 logs without opening a console window under `pythonw.exe`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_chat_sync.config import SyncConfig  # noqa: E402
from agent_chat_sync.sync_engine import SyncEngine  # noqa: E402

MAX_LOG_BYTES = 2 * 1024 * 1024
LOG_BACKUPS = 2


def _default_config_dir() -> Path:
    return Path.home() / ".config" / "agent-chat-sync"


def _rotate_log_if_needed(log_path: Path) -> None:
    if not log_path.is_file():
        return
    try:
        if log_path.stat().st_size < MAX_LOG_BYTES:
            return
        for idx in range(LOG_BACKUPS, 0, -1):
            src = log_path if idx == 1 else log_path.with_name(f"{log_path.name}.{idx - 1}")
            dst = log_path.with_name(f"{log_path.name}.{idx}")
            if src.exists():
                if dst.exists():
                    dst.unlink()
                src.replace(dst)
    except OSError:
        pass


def _append_log(log_path: Path, message: str) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _rotate_log_if_needed(log_path)
    ts = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    with log_path.open("a", encoding="utf-8") as f:
        f.write(f"[{ts}] {message}\n")


class _SingleInstanceLock:
    """Cross-platform non-blocking file lock."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fp = None

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = self.lock_path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                self._fp.seek(0)
                if self._fp.tell() == 0:
                    self._fp.write(b"0")
                    self._fp.flush()
                    self._fp.seek(0)
                msvcrt.locking(self._fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            self._fp.close()
            self._fp = None
            return False

    def release(self) -> None:
        if self._fp is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._fp.seek(0)
                msvcrt.locking(self._fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._fp.close()
            self._fp = None


def main(argv: list[str] | None = None) -> int:
    default_dir = _default_config_dir()
    parser = argparse.ArgumentParser(description="Silent scheduled runner for agent-chat-sync")
    parser.add_argument(
        "--config",
        default=str(default_dir / "config.json"),
        help="Path to JSON sync config",
    )
    parser.add_argument(
        "--log-file",
        default=str(default_dir / "sync.log"),
        help="Path to rotating log file",
    )
    parser.add_argument(
        "--ignore-idle",
        action="store_true",
        help="Override idle threshold for immediate export",
    )
    args = parser.parse_args(argv)

    cfg_path = Path(args.config)
    log_path = Path(args.log_file)
    lock = _SingleInstanceLock(log_path.parent / "sync.lock")
    if not lock.acquire():
        _append_log(log_path, "SKIP another sync instance is already running")
        return 0

    try:
        if not cfg_path.is_file():
            _append_log(log_path, f"ERROR config file not found: {cfg_path}")
            return 1

        cfg = SyncConfig.from_json_file(cfg_path)
        if args.ignore_idle:
            cfg.ignore_idle = True

        stats = SyncEngine(cfg).run()
        summary = (
            f"OK machine={stats.machine} discovered={stats.discovered} "
            f"new={stats.exported_new} updated={stats.exported_updated} "
            f"moved={stats.moved} removed={stats.removed} "
            f"skipped_active={stats.skipped_active} skipped_unchanged={stats.skipped_unchanged} "
            f"catalog_updated={stats.catalog_updated} duration={stats.duration_seconds}s "
            f"errors={len(stats.errors)}"
        )
        _append_log(log_path, summary)
        for err in stats.errors:
            _append_log(log_path, f"  DETAIL_ERROR: {err}")
        return 1 if stats.errors else 0
    except Exception:
        _append_log(log_path, "FATAL unhandled exception:\n" + traceback.format_exc().rstrip())
        return 1
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
