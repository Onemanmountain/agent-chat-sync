#!/usr/bin/env python3
"""One-time static converter for historical web-chat exports (ChatGPT, Gemini, Yuanbao).

Converts exported HTML and Markdown archives into the unified `agent-chat-sync`
Markdown + YAML Frontmatter + CATALOG.jsonl + INDEX.md format using only the
Python standard library and existing `agent_chat_sync` rendering modules.

Binary attachments (PDFs, images, Office documents) are intentionally NOT copied;
only lightweight text placeholders referencing original relative paths are kept.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import sys
import urllib.parse
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_chat_sync.catalog import write_catalog_and_index
from agent_chat_sync.models import NormalizedSession, SessionMeta, ToolInvocation, Turn
from agent_chat_sync.renderer import build_rel_path, render_markdown
from agent_chat_sync.utils import LOCAL_TZ, atomic_write_text, fenced_block, fmt_iso, parse_timestamp

VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
SKIP_TAGS = frozenset({"script", "style", "svg", "noscript", "template", "button"})

CHATGPT_URL_UUID_RE = re.compile(
    r"chatgpt\.com/c/([0-9a-f]{8})-([0-9a-f]{4})-([0-9a-f]{4})-([0-9a-f]{4})-([0-9a-f]{12})",
    re.I,
)
CHATGPT_EXPORT_TIME_RE = re.compile(
    r"Exported by.*?at\s+(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))",
    re.S,
)
GEMINI_META_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
GEMINI_MD_PREFIX_RE = re.compile(r"^(\d{2})(\d{2})(\d{2})-(.+)$")
YUANBAO_FN_TS_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})-(.+)$")
YUANBAO_URL_UUID_RE = re.compile(r"/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b", re.I)
YUANBAO_CACHE_TURN_RE = re.compile(
    r"^##\s+第\d+条\s*·\s*(用户|元宝|助手|User|Assistant)\s*·\s*(\d{4}-\d{2}-\d{2}T\S+)\s*$",
    re.M,
)
SEARCH_WEB_LINE_RE = re.compile(r"^\*Searched web for (.+)\*$")
CITE_ARTIFACT_RE = re.compile(r"\[cite_(?:start|end)\]")


@dataclass
class _Node:
    """Lightweight HTML DOM node built with stdlib HTMLParser."""

    tag: str  # "#text" for text nodes, "#root" for document root
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[_Node] = field(default_factory=list)
    text: str = ""

    @property
    def classes(self) -> set[str]:
        raw = self.attrs.get("class", "")
        return set(raw.split()) if raw else set()

    def has_class(self, cls: str) -> bool:
        return cls in self.classes

    def find_first(self, tag: str | None = None, cls: str | None = None, attr_match: tuple[str, str] | None = None) -> _Node | None:
        for ch in self.children:
            if ch.tag == "#text":
                continue
            ok = True
            if tag is not None and ch.tag != tag:
                ok = False
            if ok and cls is not None and not ch.has_class(cls):
                ok = False
            if ok and attr_match is not None and ch.attrs.get(attr_match[0]) != attr_match[1]:
                ok = False
            if ok:
                return ch
            found = ch.find_first(tag=tag, cls=cls, attr_match=attr_match)
            if found is not None:
                return found
        return None

    def find_all(self, tag: str | None = None, cls: str | None = None) -> list[_Node]:
        out: list[_Node] = []
        for ch in self.children:
            if ch.tag == "#text":
                continue
            ok = True
            if tag is not None and ch.tag != tag:
                ok = False
            if ok and cls is not None and not ch.has_class(cls):
                ok = False
            if ok:
                out.append(ch)
            out.extend(ch.find_all(tag=tag, cls=cls))
        return out

    def raw_text(self) -> str:
        if self.tag == "#text":
            return self.text
        return "".join(ch.raw_text() for ch in self.children)


class _DOMBuilder(HTMLParser):
    """Tolerant HTML-to-DOM tree builder using only Python stdlib."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("#root")
        self.stack: list[_Node] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        node = _Node(tag_l, attr_map)
        self.stack[-1].children.append(node)
        if tag_l not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        node = _Node(tag_l, attr_map)
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in VOID_TAGS:
            return
        # Unwind stack to matching open tag if present
        for idx in range(len(self.stack) - 1, 0, -1):
            if self.stack[idx].tag == tag_l:
                del self.stack[idx:]
                return

    def handle_data(self, data: str) -> None:
        if data:
            self.stack[-1].children.append(_Node("#text", text=data))


def parse_html_dom(html_text: str) -> _Node:
    builder = _DOMBuilder()
    builder.feed(html_text)
    builder.close()
    return builder.root


def _collapse_ws(text: str) -> str:
    return re.sub(r"[ \t\r\n]+", " ", text)


def _wrap_inline_marker(inner: str, marker: str) -> str:
    """Wrap inline Markdown formatting while keeping leading/trailing spaces outside markers."""
    if not inner or not inner.strip():
        return inner
    lead_len = len(inner) - len(inner.lstrip(" "))
    trail_len = len(inner) - len(inner.rstrip(" "))
    lead = inner[:lead_len]
    trail = inner[len(inner) - trail_len :] if trail_len else ""
    core = inner.strip(" ")
    return f"{lead}{marker}{core}{marker}{trail}"


def _inline_code_span(text: str) -> str:
    """Safely wrap text in backticks even if it contains backticks."""
    s = text.replace("\n", " ")
    max_ticks = 0
    for m in re.finditer(r"`+", s):
        max_ticks = max(max_ticks, len(m.group(0)))
    ticks = "`" * (max_ticks + 1)
    if s.startswith("`") or s.endswith("`") or (s.startswith(" ") and s.endswith(" ") and s.strip()):
        return f"{ticks} {s} {ticks}"
    return f"{ticks}{s}{ticks}"


class _HTMLToMarkdown:
    """Convert ChatGPT Exporter and Gemini Exporter DOM subtrees into clean Markdown."""

    def __init__(self, asset_prefix: str = "", omit_thoughts: bool = True) -> None:
        self.asset_prefix = asset_prefix.strip("/")
        self.omit_thoughts = omit_thoughts

    def convert(self, node: _Node) -> str:
        raw = self._render_children(node, list_depth=0)
        cleaned = CITE_ARTIFACT_RE.sub("", raw)
        # Normalize blank lines & trailing spaces
        lines = [ln.rstrip() for ln in cleaned.splitlines()]
        out: list[str] = []
        blank_run = 0
        for ln in lines:
            if not ln:
                blank_run += 1
                if blank_run <= 1 and out:
                    out.append("")
            else:
                blank_run = 0
                out.append(ln)
        return "\n".join(out).strip()

    def _should_skip(self, node: _Node) -> bool:
        if node.tag in SKIP_TAGS:
            return True
        cls = node.classes
        if "sr-only" in cls or "gem-code-header" in cls or "gem-copy-btn" in cls:
            return True
        if "gem-prompt-toggle" in cls or "gem-citation-group" in cls or "data-footnote-backref" in cls:
            return True
        if self.omit_thoughts and ("gem-thoughts" in cls or "gem-thought" in cls):
            return True
        return False

    def _render_children(
        self,
        node: _Node,
        list_depth: int,
        inline: bool = False,
        preserve_newlines: bool = False,
    ) -> str:
        parts: list[str] = []
        for ch in node.children:
            parts.append(
                self._render_node(
                    ch,
                    list_depth=list_depth,
                    inline=inline,
                    preserve_newlines=preserve_newlines,
                )
            )
        return "".join(parts)

    def _render_node(
        self,
        node: _Node,
        list_depth: int = 0,
        inline: bool = False,
        preserve_newlines: bool = False,
    ) -> str:
        if node.tag == "#text":
            if preserve_newlines:
                return node.text.replace("\r\n", "\n").replace("\r", "\n")
            return _collapse_ws(node.text)

        if self._should_skip(node):
            return ""

        tag = node.tag
        cls = node.classes

        # Gemini KaTeX math blocks & inline math
        if "gem-math-inline" in cls or "gem-math-block" in cls:
            ann = node.find_first(tag="annotation", attr_match=("encoding", "application/x-tex"))
            tex = ann.raw_text().strip() if ann is not None else node.raw_text().strip()
            if not tex:
                return ""
            if "gem-math-block" in cls:
                if inline:
                    return f" ${tex}$ "
                return f"\n\n$$\n{tex}\n$$\n\n"
            return f"${tex}$"

        # Gemini attachment card (PDF/Office/etc.)
        if tag == "a" and ("gem-att-card" in cls or "gem-att-file" in cls):
            href = urllib.parse.unquote(node.attrs.get("href", "").strip())
            fname = node.attrs.get("download", "").strip()
            if not fname:
                name_node = node.find_first(cls="gem-att-name")
                fname = name_node.raw_text().strip() if name_node is not None else Path(href).name
            rel_ref = f"{self.asset_prefix}/{href}" if (self.asset_prefix and href and not href.startswith("http")) else href
            if rel_ref:
                return f"\n\n> [附件] {fname or '未命名附件'}（原始相对路径：`{rel_ref}`）\n\n"
            return f"\n\n> [附件] {fname or '未命名附件'}\n\n"

        # Gemini image figure block
        if tag == "figure" and ("gem-image-block" in cls or "gem-figure" in cls):
            img = node.find_first(tag="img")
            if img is not None:
                src = urllib.parse.unquote(img.attrs.get("src", "").strip())
                alt = img.attrs.get("alt", "").strip() or Path(src).name or "图片"
                rel_ref = f"{self.asset_prefix}/{src}" if (self.asset_prefix and src and not src.startswith("http")) else src
                if rel_ref and not rel_ref.startswith("data:"):
                    return f"\n\n> [图片] {alt}（原始相对路径：`{rel_ref}`）\n\n"
                return f"\n\n> [图片] {alt}\n\n"

        # Gemini missing asset notice
        if "gem-missing-asset" in cls:
            txt = self._render_children(node, list_depth=list_depth, inline=True).strip()
            return f"\n\n> {txt}\n\n" if txt else ""

        # Code block (<pre> or <div class="gem-code-block">)
        if tag == "pre":
            code_node = node.find_first(tag="code")
            lang = ""
            if code_node is not None:
                for c in code_node.classes:
                    if c.startswith("language-"):
                        lang = c[len("language-") :]
                        break
                code_text = code_node.raw_text()
            else:
                code_text = node.raw_text()
            return f"\n\n{fenced_block(code_text, lang)}\n\n"

        if tag == "code":
            txt = node.raw_text()
            return _inline_code_span(txt) if txt else ""

        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            lvl = int(tag[1])
            inner = self._render_children(node, list_depth=list_depth, inline=True).strip()
            if not inner:
                return ""
            return f"\n\n{'#' * lvl} {inner}\n\n"

        if tag == "p":
            keep_nl = preserve_newlines or ("no-katex" in cls)
            inner = self._render_children(
                node,
                list_depth=list_depth,
                inline=(not keep_nl),
                preserve_newlines=keep_nl,
            ).strip()
            if not inner:
                return ""
            if inline and not keep_nl:
                return inner
            return f"\n\n{inner}\n\n"

        if tag == "br":
            return "  \n" if not inline else " "

        if tag == "hr":
            return "\n\n---\n\n"

        if tag in ("strong", "b"):
            inner = self._render_children(node, list_depth=list_depth, inline=True)
            return _wrap_inline_marker(inner, "**")

        if tag in ("em", "i"):
            inner = self._render_children(node, list_depth=list_depth, inline=True)
            return _wrap_inline_marker(inner, "*")

        if tag in ("del", "s"):
            inner = self._render_children(node, list_depth=list_depth, inline=True)
            return _wrap_inline_marker(inner, "~~")

        if tag == "a":
            href = node.attrs.get("href", "").strip()
            inner = self._render_children(node, list_depth=list_depth, inline=True).strip()
            if not inner:
                return ""
            if not href or href.startswith("#") or href.startswith("javascript:"):
                return inner
            if inner == href:
                return href
            return f"[{inner}]({href})"

        if tag == "img":
            src = urllib.parse.unquote(node.attrs.get("src", "").strip())
            alt = node.attrs.get("alt", "").strip() or Path(src).name or "图片"
            if src and not src.startswith("data:"):
                rel_ref = f"{self.asset_prefix}/{src}" if (self.asset_prefix and not src.startswith("http")) else src
                return f"[图片：{alt}（`{rel_ref}`）]"
            return f"[图片：{alt}]"

        if tag == "blockquote":
            inner = self._render_children(node, list_depth=list_depth, inline=False).strip()
            if not inner:
                return ""
            quoted = "\n".join(f"> {ln}" if ln.strip() else ">" for ln in inner.splitlines())
            return f"\n\n{quoted}\n\n"

        if tag in ("ul", "ol"):
            return self._render_list(node, ordered=(tag == "ol"), list_depth=list_depth)

        if tag == "table":
            return self._render_table(node)

        if tag == "sup":
            inner = self._render_children(node, list_depth=list_depth, inline=True).strip()
            return f"^{inner}" if inner else ""

        if tag == "sub":
            inner = self._render_children(node, list_depth=list_depth, inline=True).strip()
            return f"_{inner}" if inner else ""

        # Generic container (div, section, span, etc.)
        return self._render_children(
            node,
            list_depth=list_depth,
            inline=inline,
            preserve_newlines=preserve_newlines,
        )

    def _render_list(self, node: _Node, ordered: bool, list_depth: int) -> str:
        start = 1
        if ordered:
            try:
                start = int(node.attrs.get("start", "1"))
            except ValueError:
                start = 1
        lines: list[str] = []
        indent = "  " * list_depth
        idx = start
        for ch in node.children:
            if ch.tag != "li":
                continue
            marker = f"{idx}." if ordered else "-"
            idx += 1
            body_parts: list[str] = []
            sublist_parts: list[str] = []
            for sub in ch.children:
                if sub.tag in ("ul", "ol"):
                    rendered_sub = self._render_list(sub, ordered=(sub.tag == "ol"), list_depth=list_depth + 1).strip("\n")
                    if rendered_sub:
                        sublist_parts.append(rendered_sub)
                else:
                    rendered_item = self._render_node(sub, list_depth=list_depth + 1, inline=False)
                    if rendered_item:
                        body_parts.append(rendered_item)
            body_text = "".join(body_parts).strip()
            if body_text:
                body_lines = [ln.rstrip() for ln in body_text.splitlines()]
                # Drop consecutive blank lines inside list item
                compact_lines: list[str] = []
                for bl in body_lines:
                    if not bl and compact_lines and not compact_lines[-1]:
                        continue
                    compact_lines.append(bl)
                first = compact_lines[0] if compact_lines else ""
                lines.append(f"{indent}{marker} {first}".rstrip())
                cont_indent = indent + (" " * (len(marker) + 1))
                for extra in compact_lines[1:]:
                    lines.append(f"{cont_indent}{extra}".rstrip() if extra else "")
            else:
                lines.append(f"{indent}{marker}")
            for sub_txt in sublist_parts:
                lines.append(sub_txt)
        if not lines:
            return ""
        joined = "\n".join(lines)
        if list_depth == 0:
            return f"\n\n{joined}\n\n"
        return f"\n{joined}\n"

    def _render_table(self, node: _Node) -> str:
        rows: list[list[str]] = []
        for tr in node.find_all(tag="tr"):
            cells: list[str] = []
            for cell in tr.children:
                if cell.tag not in ("th", "td"):
                    continue
                txt = self._render_children(cell, list_depth=0, inline=True)
                txt = re.sub(r"\s*\n+\s*", " ", txt).strip()
                txt = txt.replace("|", "\\|")
                cells.append(txt)
            if cells:
                rows.append(cells)
        if not rows:
            return ""
        col_count = max(len(r) for r in rows)
        norm_rows = [r + [""] * (col_count - len(r)) for r in rows]
        header = "| " + " | ".join(norm_rows[0]) + " |"
        sep = "| " + " | ".join(["---"] * col_count) + " |"
        body = ["| " + " | ".join(r) + " |" for r in norm_rows[1:]]
        return "\n\n" + "\n".join([header, sep, *body]) + "\n\n"


def _file_mtime(path: Path) -> dt.datetime:
    return dt.datetime.fromtimestamp(path.stat().st_mtime, tz=dt.timezone.utc).astimezone(LOCAL_TZ)


def _deterministic_id(namespace: str, name: str, hint: str = "") -> str:
    digest = hashlib.sha256(f"{namespace}:{name}".encode("utf-8")).hexdigest()
    clean_hint = re.sub(r"[^0-9a-fA-F]", "", hint).lower()
    if clean_hint:
        return f"{clean_hint[:6]}{digest[:10]}"
    return digest[:16]


def parse_chatgpt_html(path: Path, omit_thoughts: bool = True) -> tuple[NormalizedSession, str]:
    """Parse a ChatGPT Exporter HTML file. Returns (session, timestamp_source)."""
    html_text = path.read_text(encoding="utf-8", errors="replace")
    dom = parse_html_dom(html_text)
    conv = _HTMLToMarkdown(asset_prefix="ChatGPT-chats-repo", omit_thoughts=omit_thoughts)

    # Title & URL / Session ID
    header = dom.find_first(cls="conversation-header")
    title = ""
    session_id = ""
    ts_source = "file_mtime"
    created_at: dt.datetime | None = None

    if header is not None:
        h1 = header.find_first(tag="h1")
        if h1 is not None:
            a_tag = h1.find_first(tag="a")
            if a_tag is not None:
                title = a_tag.raw_text().strip()
                href = a_tag.attrs.get("href", "")
                m_uuid = CHATGPT_URL_UUID_RE.search(href)
                if m_uuid:
                    session_id = "-".join(m_uuid.groups()).lower()
                    # ChatGPT UUIDv8 encodes 32-bit Unix seconds in first 8 hex chars
                    ts_val = int(m_uuid.group(1), 16)
                    if m_uuid.group(3).lower().startswith("8") and 1669766400 <= ts_val <= 1798761600:
                        created_at = dt.datetime.fromtimestamp(ts_val, tz=dt.timezone.utc).astimezone(LOCAL_TZ)
                        ts_source = "chatgpt_uuidv8"
            if not title:
                title = h1.raw_text().strip()

    if not title:
        stem = path.stem
        if stem.startswith("ChatGPT-"):
            stem = stem[len("ChatGPT-") :]
        title = stem.strip() or "未命名会话"

    if not session_id:
        session_id = _deterministic_id("chatgpt-html", path.name)

    if created_at is None:
        m_exp = CHATGPT_EXPORT_TIME_RE.search(html_text)
        if m_exp:
            parsed_exp = parse_timestamp(m_exp.group(1))
            if parsed_exp is not None:
                created_at = parsed_exp
                ts_source = "export_time_fallback"
        if created_at is None:
            created_at = _file_mtime(path)
            ts_source = "file_mtime_fallback"

    turns: list[Turn] = []
    for item in dom.find_all(cls="conversation-item"):
        author_node = item.find_first(cls="author")
        role = "assistant"
        if author_node is not None and author_node.has_class("user"):
            role = "user"
        content_node = item.find_first(cls="conversation-content")
        if content_node is None:
            continue
        md = conv.convert(content_node)
        if md:
            turns.append(Turn(role=role, timestamp=None, content=md))

    meta = SessionMeta(
        agent="chatgpt",
        source="web-export",
        session_id=session_id,
        parent_session_id="",
        project="",
        project_id="",
        cwd="",
        title=title,
        created_at=created_at,
        updated_at=created_at,
        model="",
        locator=str(path),
    )
    return NormalizedSession(meta=meta, turns=turns), ts_source


def parse_gemini_html(path: Path, omit_thoughts: bool = True) -> tuple[NormalizedSession, str]:
    """Parse a Gemini Exporter HTML file. Returns (session, timestamp_source)."""
    html_text = path.read_text(encoding="utf-8", errors="replace")
    dom = parse_html_dom(html_text)
    conv = _HTMLToMarkdown(asset_prefix="Gemini-chats-repo", omit_thoughts=omit_thoughts)

    title_node = dom.find_first(cls="gem-conversation-title")
    title = title_node.raw_text().strip() if title_node is not None else ""
    if not title:
        title = re.sub(r"_[0-9a-fA-F]{6}$", "", path.stem).strip() or "未命名会话"

    meta_node = dom.find_first(cls="gem-conversation-metadata")
    meta_text = meta_node.raw_text().strip() if meta_node is not None else ""
    m_date = GEMINI_META_DATE_RE.search(meta_text)
    if m_date:
        d_obj = dt.date.fromisoformat(m_date.group(1))
        created_at = dt.datetime(d_obj.year, d_obj.month, d_obj.day, 0, 0, 0, tzinfo=LOCAL_TZ)
        ts_source = "gemini_metadata_date"
    else:
        created_at = _file_mtime(path)
        ts_source = "file_mtime_fallback"

    m_hex = re.search(r"_([0-9a-fA-F]{6})$", path.stem)
    hint = m_hex.group(1) if m_hex else ""
    session_id = _deterministic_id("gemini-html", path.name, hint=hint)

    turns: list[Turn] = []
    for sec in dom.find_all(tag="section", cls="gem-turn"):
        if sec.has_class("gem-turn-user"):
            role = "user"
            content_node = sec.find_first(cls="gem-prompt-content") or sec.find_first(cls="gem-user-bubble") or sec
        else:
            role = "assistant"
            content_node = sec.find_first(cls="gem-model-content") or sec
        md = conv.convert(content_node)
        if md:
            turns.append(Turn(role=role, timestamp=None, content=md))

    meta = SessionMeta(
        agent="gemini",
        source="web-export",
        session_id=session_id,
        parent_session_id="",
        project="",
        project_id="",
        cwd="",
        title=title,
        created_at=created_at,
        updated_at=created_at,
        model="gemini",
        locator=str(path),
    )
    return NormalizedSession(meta=meta, turns=turns), ts_source


def parse_gemini_md(path: Path) -> tuple[NormalizedSession, str]:
    """Parse an Antigravity/Gemini Markdown conversation export."""
    text = path.read_text(encoding="utf-8", errors="replace")
    mtime = _file_mtime(path)

    m_fn = GEMINI_MD_PREFIX_RE.match(path.stem)
    if m_fn:
        yy, mm, dd, rest_title = int(m_fn.group(1)), int(m_fn.group(2)), int(m_fn.group(3)), m_fn.group(4).strip()
        created_at = dt.datetime(2000 + yy, mm, dd, 0, 0, 0, tzinfo=LOCAL_TZ)
        updated_at = mtime if mtime >= created_at else created_at
        title = rest_title or path.stem
        ts_source = "filename_yymmdd_and_mtime"
    else:
        created_at = mtime
        updated_at = mtime
        title = path.stem.strip() or "未命名会话"
        ts_source = "file_mtime"

    # Split by exact `### User Input` / `### Planner Response` outside fenced blocks
    lines = text.splitlines()
    raw_blocks: list[tuple[str, list[str]]] = []
    cur_role: str | None = None
    cur_lines: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for ln in lines:
        stripped = ln.strip()
        if not in_fence:
            m_f = re.match(r"^\s{0,3}(`{3,}|~{3,})(.*)$", ln)
            if m_f and not (m_f.group(1)[0] == "`" and "`" in m_f.group(2)):
                in_fence = True
                fence_char = m_f.group(1)[0]
                fence_len = len(m_f.group(1))
        else:
            if stripped and set(stripped) == {fence_char} and len(stripped) >= fence_len:
                in_fence = False
                fence_char = ""
                fence_len = 0

        if not in_fence and stripped in ("### User Input", "### Planner Response"):
            if cur_role is not None:
                raw_blocks.append((cur_role, cur_lines))
            cur_role = "user" if stripped == "### User Input" else "assistant"
            cur_lines = []
            continue
        if cur_role is not None:
            cur_lines.append(ln)
    if cur_role is not None:
        raw_blocks.append((cur_role, cur_lines))

    turns: list[Turn] = []
    pending_searches: list[ToolInvocation] = []
    for role, blk_lines in raw_blocks:
        if role == "user":
            # Pull trailing `*Searched web for ...*` tool trace lines out of user turn
            kept: list[str] = []
            searches_here: list[ToolInvocation] = []
            # Scan backwards past trailing blank lines & search lines
            end_idx = len(blk_lines)
            while end_idx > 0:
                s = blk_lines[end_idx - 1].strip()
                if not s:
                    end_idx -= 1
                    continue
                m_sw = SEARCH_WEB_LINE_RE.match(s)
                if m_sw:
                    searches_here.append(ToolInvocation(name="web_search", arguments=m_sw.group(1).strip()))
                    end_idx -= 1
                    continue
                break
            searches_here.reverse()
            kept = blk_lines[:end_idx]
            content = "\n".join(kept).strip()
            if content:
                turns.append(Turn(role="user", timestamp=None, content=content))
            pending_searches.extend(searches_here)
        else:
            # Also check leading search lines if any appeared inside assistant block
            start_idx = 0
            while start_idx < len(blk_lines):
                s = blk_lines[start_idx].strip()
                if not s:
                    start_idx += 1
                    continue
                m_sw = SEARCH_WEB_LINE_RE.match(s)
                if m_sw:
                    pending_searches.append(ToolInvocation(name="web_search", arguments=m_sw.group(1).strip()))
                    start_idx += 1
                    continue
                break
            content = "\n".join(blk_lines[start_idx:]).strip()
            if content or pending_searches:
                turns.append(
                    Turn(
                        role="assistant",
                        timestamp=None,
                        content=content,
                        tool_calls=list(pending_searches),
                    )
                )
                pending_searches.clear()

    meta = SessionMeta(
        agent="gemini",
        source="md-export",
        session_id=_deterministic_id("gemini-md", path.name),
        parent_session_id="",
        project="",
        project_id="",
        cwd="",
        title=title,
        created_at=created_at,
        updated_at=updated_at,
        model="",
        locator=str(path),
    )
    return NormalizedSession(meta=meta, turns=turns), ts_source


def _parse_yuanbao_desktop_cache(path: Path, text: str) -> tuple[NormalizedSession, str]:
    """Parse desktop-cache extracted Yuanbao Markdown (`## 第N条 · 角色 · ISO`)."""
    m_h1 = re.search(r"^#\s+(.+)$", text, re.M)
    title = m_h1.group(1).strip() if m_h1 else re.sub(r"^\d{8}-", "", path.stem).strip()

    m_sid = re.search(r"会话标识：\s*`([^`]+)`", text)
    session_id = m_sid.group(1).strip() if m_sid else _deterministic_id("yuanbao-cache", path.name)

    turns: list[Turn] = []
    matches = list(YUANBAO_CACHE_TURN_RE.finditer(text))
    for i, m in enumerate(matches):
        role_raw = m.group(1)
        ts_raw = m.group(2)
        role = "user" if role_raw in ("用户", "User") else "assistant"
        ts = parse_timestamp(ts_raw)
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        if body:
            turns.append(Turn(role=role, timestamp=ts, content=body))

    turn_times = [t.timestamp for t in turns if t.timestamp is not None]
    if turn_times:
        created_at = min(turn_times)
        updated_at = max(turn_times)
        ts_source = "yuanbao_cache_turn_timestamps"
    else:
        created_at = updated_at = _file_mtime(path)
        ts_source = "file_mtime_fallback"

    meta = SessionMeta(
        agent="yuanbao",
        source="desktop-cache",
        session_id=session_id,
        parent_session_id="",
        project="",
        project_id="",
        cwd="",
        title=title or "未命名会话",
        created_at=created_at,
        updated_at=updated_at,
        model="",
        locator=str(path),
    )
    return NormalizedSession(meta=meta, turns=turns), ts_source


def parse_yuanbao_md(path: Path) -> tuple[NormalizedSession, str]:
    """Parse either standard Yuanbao web-export Markdown or desktop-cache Markdown."""
    text = path.read_text(encoding="utf-8", errors="replace")
    if "## Metadata" not in text and YUANBAO_CACHE_TURN_RE.search(text):
        return _parse_yuanbao_desktop_cache(path, text)

    model = ""
    m_model = re.search(r"-\s*\*\*Model:\*\*\s*`?([^`\n]+)`?", text)
    if m_model:
        model = m_model.group(1).strip()

    created_at: dt.datetime | None = None
    ts_source = "file_mtime_fallback"
    m_time = re.search(r"-\s*\*\*Time:\*\*\s*(.+)", text)
    if m_time:
        parsed_t = parse_timestamp(m_time.group(1).strip())
        if parsed_t is not None:
            created_at = parsed_t
            ts_source = "yuanbao_metadata_and_filename"

    session_id = ""
    m_url = re.search(r"-\s*\*\*URL:\*\*\s*(\S+)", text)
    if m_url:
        m_u = YUANBAO_URL_UUID_RE.search(m_url.group(1))
        if m_u:
            session_id = m_u.group(1).lower()
    if not session_id:
        session_id = _deterministic_id("yuanbao-md", path.name)

    updated_at: dt.datetime | None = None
    title = path.stem
    m_fn = YUANBAO_FN_TS_RE.match(path.stem)
    if m_fn:
        y, mo, d, hh, mi, ss, rest_title = (
            int(m_fn.group(1)),
            int(m_fn.group(2)),
            int(m_fn.group(3)),
            int(m_fn.group(4)),
            int(m_fn.group(5)),
            int(m_fn.group(6)),
            m_fn.group(7).strip(),
        )
        updated_at = dt.datetime(y, mo, d, hh, mi, ss, tzinfo=LOCAL_TZ)
        title = rest_title or path.stem
    if created_at is None:
        created_at = updated_at or _file_mtime(path)
        ts_source = "filename_ts" if updated_at else "file_mtime_fallback"
    if updated_at is None or updated_at < created_at:
        updated_at = created_at

    # Locate `## Conversation` body and split on exact speaker headings outside code fences
    conv_idx = text.find("## Conversation")
    body_text = text[conv_idx + len("## Conversation") :] if conv_idx >= 0 else text

    lines = body_text.splitlines()
    turns: list[Turn] = []
    cur_role: str | None = None
    cur_lines: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for ln in lines:
        stripped = ln.strip()
        if not in_fence:
            m_f = re.match(r"^\s{0,3}(`{3,}|~{3,})(.*)$", ln)
            if m_f and not (m_f.group(1)[0] == "`" and "`" in m_f.group(2)):
                in_fence = True
                fence_char = m_f.group(1)[0]
                fence_len = len(m_f.group(1))
        else:
            if stripped and set(stripped) == {fence_char} and len(stripped) >= fence_len:
                in_fence = False
                fence_char = ""
                fence_len = 0

        if not in_fence and (
            stripped.startswith("### 🧑‍💻 User")
            or stripped == "### User"
            or stripped.startswith("### 🤖 Assistant")
            or stripped == "### Assistant"
        ):
            if cur_role is not None:
                content = "\n".join(cur_lines).strip()
                if content:
                    turns.append(Turn(role=cur_role, timestamp=None, content=content))
            cur_role = "user" if "User" in stripped else "assistant"
            cur_lines = []
            continue
        if cur_role is not None:
            cur_lines.append(ln)

    if cur_role is not None:
        content = "\n".join(cur_lines).strip()
        if content:
            turns.append(Turn(role=cur_role, timestamp=None, content=content))

    meta = SessionMeta(
        agent="yuanbao",
        source="web-export",
        session_id=session_id,
        parent_session_id="",
        project="",
        project_id="",
        cwd="",
        title=title or "未命名会话",
        created_at=created_at,
        updated_at=updated_at,
        model=model,
        locator=str(path),
    )
    return NormalizedSession(meta=meta, turns=turns), ts_source


def select_representative_samples(
    cg_files: list[Path],
    gm_html_files: list[Path],
    gm_md_files: list[Path],
    yb_files: list[Path],
    per_platform: int,
) -> tuple[list[Path], list[Path], list[Path], list[Path]]:
    """Select diverse representative files per platform for visual QA."""

    def pick_chatgpt() -> list[Path]:
        chosen: list[Path] = []
        # 1. UUIDv8 with attachments
        for f in cg_files:
            t = f.read_text(encoding="utf-8", errors="replace")
            if 'class="attachments"' in t and re.search(r"chatgpt\.com/c/[0-9a-f]{8}-[0-9a-f]{4}-8", t):
                chosen.append(f)
                break
        # 2. UUIDv8 with code block + table + math
        for f in cg_files:
            if f in chosen:
                continue
            t = f.read_text(encoding="utf-8", errors="replace")
            if "<pre>" in t and "<table" in t and ("$$" in t or "\\(" in t) and re.search(r"chatgpt\.com/c/[0-9a-f]{8}-[0-9a-f]{4}-8", t):
                chosen.append(f)
                break
        # 3. Older UUIDv4 fallback sample
        for f in cg_files:
            if f in chosen:
                continue
            t = f.read_text(encoding="utf-8", errors="replace")
            if re.search(r"chatgpt\.com/c/[0-9a-f]{8}-[0-9a-f]{4}-4", t):
                chosen.append(f)
                break
        for f in cg_files:
            if len(chosen) >= per_platform:
                break
            if f not in chosen:
                chosen.append(f)
        return chosen[:per_platform]

    def pick_gemini() -> tuple[list[Path], list[Path]]:
        html_chosen: list[Path] = []
        md_chosen: list[Path] = []
        target_md = 1 if (gm_md_files and per_platform >= 2) else 0
        target_html = max(0, per_platform - target_md)
        # 1. Gemini HTML with KaTeX math + tables
        for f in gm_html_files:
            t = f.read_text(encoding="utf-8", errors="replace")
            if "application/x-tex" in t and "<table" in t and "gem-math-block" in t:
                html_chosen.append(f)
                break
        # 2. Gemini HTML with PDF attachment + code block + citation
        for f in gm_html_files:
            if f in html_chosen:
                continue
            t = f.read_text(encoding="utf-8", errors="replace")
            if "gem-att-card" in t and "<pre>" in t and "gem-citation-ref" in t:
                html_chosen.append(f)
                break
        for f in gm_html_files:
            if len(html_chosen) >= target_html:
                break
            if f not in html_chosen:
                html_chosen.append(f)
        # 3. Gemini MD with web search trace
        for f in gm_md_files:
            if len(md_chosen) >= target_md:
                break
            if "*Searched web for " in f.read_text(encoding="utf-8", errors="replace"):
                md_chosen.append(f)
        for f in gm_md_files:
            if len(md_chosen) >= target_md:
                break
            if f not in md_chosen:
                md_chosen.append(f)
        return html_chosen, md_chosen

    def pick_yuanbao() -> list[Path]:
        chosen: list[Path] = []
        # 1. Standard Yuanbao with References
        for f in yb_files:
            t = f.read_text(encoding="utf-8", errors="replace")
            if "## Metadata" in t and "### References" in t:
                chosen.append(f)
                break
        # 2. Standard Yuanbao without References (clean prose / multi-turn)
        for f in yb_files:
            if f in chosen:
                continue
            t = f.read_text(encoding="utf-8", errors="replace")
            if "## Metadata" in t and "### References" not in t and t.count("### 🤖 Assistant") >= 2:
                chosen.append(f)
                break
        # 3. Desktop-cache Yuanbao with exact per-turn timestamps
        for f in yb_files:
            if f in chosen:
                continue
            t = f.read_text(encoding="utf-8", errors="replace")
            if "## Metadata" not in t and YUANBAO_CACHE_TURN_RE.search(t):
                chosen.append(f)
                break
        for f in yb_files:
            if len(chosen) >= per_platform:
                break
            if f not in chosen:
                chosen.append(f)
        return chosen[:per_platform]

    cg_sel = pick_chatgpt()
    gm_html_sel, gm_md_sel = pick_gemini()
    yb_sel = pick_yuanbao()
    return cg_sel, gm_html_sel, gm_md_sel, yb_sel


def run_import(
    source_dir: Path,
    out_root: Path,
    machine: str = "Web-Archive",
    detail: str = "compact",
    sample_per_platform: int = 0,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute static conversion and return structured statistics."""
    synced_at = dt.datetime.now(tz=LOCAL_TZ)
    omit_thoughts = detail == "compact"

    cg_dir = source_dir / "ChatGPT-chats-repo"
    gm_dir = source_dir / "Gemini-chats-repo"
    yb_dir = source_dir / "Yuanbao-chats-repo"

    cg_files = sorted(cg_dir.glob("*.html")) if cg_dir.is_dir() else []
    gm_html_files = sorted(gm_dir.glob("*.html")) if gm_dir.is_dir() else []
    gm_md_files = sorted(gm_dir.glob("*.md")) if gm_dir.is_dir() else []
    yb_files = sorted(yb_dir.glob("*.md")) if yb_dir.is_dir() else []

    if sample_per_platform > 0:
        cg_files, gm_html_files, gm_md_files, yb_files = select_representative_samples(
            cg_files, gm_html_files, gm_md_files, yb_files, sample_per_platform
        )

    tasks: list[tuple[str, Path]] = []
    tasks.extend(("chatgpt_html", p) for p in cg_files)
    tasks.extend(("gemini_html", p) for p in gm_html_files)
    tasks.extend(("gemini_md", p) for p in gm_md_files)
    tasks.extend(("yuanbao_md", p) for p in yb_files)

    machine_dir = out_root / machine
    state_entries: dict[str, dict[str, Any]] = {}
    used_rel_paths: set[str] = set()

    stats: dict[str, Any] = {
        "machine": machine,
        "detail": detail,
        "sample_per_platform": sample_per_platform,
        "dry_run": dry_run,
        "total_discovered": len(tasks),
        "exported": 0,
        "skipped_empty": 0,
        "total_bytes": 0,
        "by_kind": {},
        "timestamp_sources": {},
        "errors": [],
        "outputs": [],
    }

    for kind, src_path in tasks:
        stats["by_kind"][kind] = stats["by_kind"].get(kind, 0) + 1
        try:
            if kind == "chatgpt_html":
                sess, ts_src = parse_chatgpt_html(src_path, omit_thoughts=omit_thoughts)
            elif kind == "gemini_html":
                sess, ts_src = parse_gemini_html(src_path, omit_thoughts=omit_thoughts)
            elif kind == "gemini_md":
                sess, ts_src = parse_gemini_md(src_path)
            else:
                sess, ts_src = parse_yuanbao_md(src_path)
        except Exception as exc:  # noqa: BLE001
            stats["errors"].append(f"{kind}:{src_path.name}: {exc}")
            continue

        stats["timestamp_sources"][ts_src] = stats["timestamp_sources"].get(ts_src, 0) + 1
        rendered, visible_count = render_markdown(machine, sess, synced_at, detail=detail)
        if visible_count == 0:
            stats["skipped_empty"] += 1
            continue

        rel_path = build_rel_path(sess.meta)
        rel_posix = rel_path.as_posix()
        # Guard against rare filename collision
        if rel_posix.lower() in used_rel_paths:
            extra_hash = hashlib.sha256(str(src_path).encode("utf-8")).hexdigest()[:6]
            rel_path = rel_path.with_name(f"{rel_path.stem}_{extra_hash}{rel_path.suffix}")
            rel_posix = rel_path.as_posix()
        used_rel_paths.add(rel_posix.lower())

        encoded_len = len(rendered.encode("utf-8"))
        stats["exported"] += 1
        stats["total_bytes"] += encoded_len

        target_path = machine_dir / rel_path
        if not dry_run:
            atomic_write_text(target_path, rendered)

        state_key = f"{sess.meta.agent}:{sess.meta.session_id}"
        if state_key in state_entries:
            state_key = f"{state_key}:{hashlib.sha256(src_path.name.encode('utf-8')).hexdigest()[:6]}"

        state_entries[state_key] = {
            "date": sess.meta.created_at.strftime("%Y-%m-%d"),
            "created_at": fmt_iso(sess.meta.created_at),
            "updated_at": fmt_iso(sess.meta.updated_at),
            "agent": sess.meta.agent,
            "source": sess.meta.source,
            "project": sess.meta.project,
            "title": sess.meta.title,
            "session_id": sess.meta.session_id,
            "parent_session_id": "",
            "message_count": visible_count,
            "rel_path": rel_posix,
            "empty": False,
        }
        if sample_per_platform > 0:
            stats["outputs"].append(
                {
                    "kind": kind,
                    "source_file": src_path.name,
                    "rel_path": rel_posix,
                    "abs_path": str(target_path),
                    "created_at": fmt_iso(sess.meta.created_at),
                    "updated_at": fmt_iso(sess.meta.updated_at),
                    "timestamp_source": ts_src,
                    "message_count": visible_count,
                    "bytes": encoded_len,
                }
            )

    if not dry_run:
        cat_path, idx_path = write_catalog_and_index(
            machine_dir=machine_dir,
            machine=machine,
            state_entries=state_entries,
            synced_at=synced_at,
            detail=detail,
        )
        stats["catalog_path"] = str(cat_path)
        stats["index_path"] = str(idx_path)

    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Convert historical ChatGPT/Gemini/Yuanbao web exports into agent-chat-sync format.")
    parser.add_argument("--source-dir", type=Path, required=True, help="Root directory containing ChatGPT-chats-repo, Gemini-chats-repo, Yuanbao-chats-repo")
    parser.add_argument("--out-root", type=Path, required=True, help="Output sync root (files will be written under <out-root>/<machine>/)")
    parser.add_argument("--machine", default="Web-Archive", help="Target sibling folder name under out-root (default: Web-Archive)")
    parser.add_argument("--detail", choices=("compact", "full"), default="compact", help="Rendering detail level (default: compact)")
    parser.add_argument("--sample", type=int, default=0, help="Convert N representative samples per platform (0 = convert all)")
    parser.add_argument("--dry-run", action="store_true", help="Parse and measure output size without writing files")
    args = parser.parse_args(argv)

    result = run_import(
        source_dir=args.source_dir,
        out_root=args.out_root,
        machine=args.machine,
        detail=args.detail,
        sample_per_platform=args.sample,
        dry_run=args.dry_run,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
