"""Shared filesystem, SQLite, timestamp, compression, and Markdown utilities."""

from __future__ import annotations

import datetime as dt
import io
import os
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Iterator

LOCAL_TZ = dt.datetime.now().astimezone().tzinfo or dt.timezone(dt.timedelta(hours=8))
INVALID_FS_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
WHITESPACE_RE = re.compile(r"\s+")
FENCE_OPEN_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
ATX_HEADING_RE = re.compile(r"^(\s{0,3})(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
SETEXT_H1_RE = re.compile(r"^\s{0,3}=+[ \t]*$")


def ro_connect(db_path: Path) -> sqlite3.Connection:
    """Open an SQLite database strictly in read-only mode."""
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=5.0)


def parse_timestamp(val: Any) -> dt.datetime | None:
    """Parse epoch seconds/milliseconds or ISO-8601 strings into local timezone."""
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
    """Format a datetime as second-precision ISO-8601 in local timezone."""
    return d.astimezone(LOCAL_TZ).isoformat(timespec="seconds")


def sanitize_segment(text: str, max_len: int = 50, fallback: str = "untitled") -> str:
    """Sanitize a path or filename component for Windows/macOS/Linux compatibility."""
    cleaned = INVALID_FS_CHARS_RE.sub("_", text or "")
    cleaned = WHITESPACE_RE.sub(" ", cleaned).strip().rstrip(". ")
    if not cleaned:
        return fallback
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(". ")
    return cleaned or fallback


def short_session_id(session_id: str) -> str:
    """Extract a short 8-char collision-resistant identifier from a session ID."""
    sid = session_id or ""
    m = re.match(r"^\d{8}_\d{6}_([A-Za-z0-9]+)$", sid)
    if m:
        return m.group(1)[:8].lower()
    clean = re.sub(r"[^A-Za-z0-9]", "", sid)
    if clean.startswith("local") and len(clean) > 13:
        clean = clean[5:]
    return (clean[:8] or "00000000").lower()


def norm_win_path(p: str | None) -> str:
    """Normalize a filesystem path for case-insensitive prefix matching."""
    if not p:
        return ""
    return os.path.normpath(p).rstrip("\\/").lower()


def compact_one_line(text: str, max_len: int) -> str:
    """Collapse whitespace to a single line and truncate cleanly."""
    s = WHITESPACE_RE.sub(" ", text or "").strip()
    if len(s) > max_len:
        return s[:max_len].rstrip() + "..."
    return s


def fenced_block(text: str, lang: str = "text") -> str:
    """Wrap text in a Markdown fenced code block immune to inner backticks."""
    body = (text or "").rstrip("\n")
    max_ticks = 2
    for m in re.finditer(r"`{3,}", body):
        max_ticks = max(max_ticks, len(m.group(0)))
    fence = "`" * (max_ticks + 1)
    return f"{fence}{lang}\n{body}\n{fence}"


def yaml_quote(val: str) -> str:
    """Quote a string safely for YAML frontmatter."""
    escaped = (val or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def _step_fence(line: str, fence_char: str, fence_len: int) -> tuple[str, int, bool]:
    """Track Markdown fenced code block state; returns (char, len, inside_fence_for_this_line)."""
    if not fence_char:
        m = FENCE_OPEN_RE.match(line)
        if m:
            seq, rest = m.group(1), m.group(2)
            if not (seq[0] == "`" and "`" in rest):
                return seq[0], len(seq), True
        return "", 0, False
    stripped = line.strip()
    if stripped and set(stripped) == {fence_char} and len(stripped) >= fence_len:
        return "", 0, True
    return fence_char, fence_len, True


def demote_markdown_headings(text: str, target_top_level: int = 4) -> str:
    """Demote headings outside fenced code blocks so highest level >= target_top_level."""
    if not text:
        return text
    lines = text.splitlines()

    normalized: list[str] = []
    fc, fl = "", 0
    i = 0
    while i < len(lines):
        line = lines[i]
        fc, fl, in_fence = _step_fence(line, fc, fl)
        if in_fence:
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

    min_level: int | None = None
    fc, fl = "", 0
    for line in normalized:
        fc, fl, in_fence = _step_fence(line, fc, fl)
        if in_fence:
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

    out: list[str] = []
    fc, fl = "", 0
    for line in normalized:
        fc, fl, in_fence = _step_fence(line, fc, fl)
        if in_fence:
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


def fold_adjacent_tool_names(names: list[str]) -> list[str]:
    """Collapse consecutive identical tool names without altering sequence order."""
    folded: list[str] = []
    i = 0
    while i < len(names):
        cur = names[i] or "unknown"
        j = i + 1
        while j < len(names) and (names[j] or "unknown") == cur:
            j += 1
        cnt = j - i
        if cnt > 1:
            folded.append(f"{cur} [x{cnt}]" if cur.endswith(")") else f"{cur} (x{cnt})")
        else:
            folded.append(cur)
        i = j
    return folded


def iter_rollout_lines(path: Path) -> Iterator[str]:
    """Yield UTF-8 text lines from plain `.jsonl` or Zstandard `.jsonl.zst` files."""
    if path.suffix != ".zst":
        with path.open("r", encoding="utf-8", errors="replace") as f:
            yield from f
        return

    try:
        from compression import zstd  # type: ignore

        with path.open("rb") as raw_f:
            with zstd.open(raw_f, mode="rt", encoding="utf-8", errors="replace") as txt_f:
                yield from txt_f
        return
    except ImportError:
        pass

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

    zstd_bin = shutil.which("zstd")
    if zstd_bin:
        kwargs: dict[str, Any] = {"capture_output": True, "check": True}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run([zstd_bin, "-dc", str(path)], **kwargs)
        for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
            yield line
        return

    raise RuntimeError(f"无法解压 {path.name}：未检测到 compression.zstd、zstandard 库或 zstd 命令")


def atomic_write_text(target: Path, content: str, encoding: str = "utf-8") -> None:
    """Write text atomically via same-directory temp file and os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with tmp_path.open("w", encoding=encoding, newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        last_err: OSError | None = None
        for attempt in range(3):
            try:
                os.replace(tmp_path, target)
                return
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.05 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
