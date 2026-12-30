"""Unit and regression test suite for agent-chat-sync."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_chat_sync.adapters.antigravity import AntigravityAdapter
from agent_chat_sync.adapters.base import BaseAdapter
from agent_chat_sync.adapters.codex import CodexAdapter, summarize_codex_tool
from agent_chat_sync.adapters.hermes import HermesAdapter
from agent_chat_sync.config import SyncConfig
from agent_chat_sync.models import NormalizedSession, SessionMeta, ToolInvocation, Turn
from agent_chat_sync.renderer import RENDERER_VERSION, render_markdown
from agent_chat_sync.state import SyncStateStore
from agent_chat_sync.sync_engine import SyncEngine
from agent_chat_sync.utils import LOCAL_TZ, demote_markdown_headings, fold_adjacent_tool_names


class _FakeAdapter(BaseAdapter):
    """In-memory mock adapter supporting mutable sessions for incremental tests."""

    def __init__(self, name: str = "codex") -> None:
        self.name = name
        self.sessions: dict[str, tuple[SessionMeta, list[Turn]]] = {}

    def put(self, meta: SessionMeta, turns: list[Turn]) -> None:
        self.sessions[meta.session_id] = (meta, turns)

    def list_sessions(self) -> list[SessionMeta]:
        return [meta for meta, _ in self.sessions.values()]

    def load_session(self, meta: SessionMeta) -> NormalizedSession | None:
        item = self.sessions.get(meta.session_id)
        if not item:
            return None
        stored_meta, turns = item
        return NormalizedSession(meta=stored_meta, turns=turns)


class TestMarkdownAndCodexHelpers(unittest.TestCase):
    def test_demote_markdown_headings(self) -> None:
        raw = (
            "# 一级标题\n"
            "## 二级标题\n"
            "### 三级标题\n"
            "#### 四级标题\n"
            "```python\n"
            "# 代码注释不应改变\n"
            "## 同样保持原样\n"
            "```\n"
            "~~~bash\n"
            "# 波浪围栏注释也不变\n"
            "~~~\n"
            "Setext H1\n"
            "=========\n"
        )
        demoted = demote_markdown_headings(raw, target_top_level=4)
        self.assertIn("#### 一级标题", demoted)
        self.assertIn("##### 二级标题", demoted)
        self.assertIn("###### 三级标题", demoted)
        self.assertIn("**四级标题**", demoted)
        self.assertIn("# 代码注释不应改变", demoted)
        self.assertIn("## 同样保持原样", demoted)
        self.assertIn("# 波浪围栏注释也不变", demoted)
        self.assertIn("#### Setext H1", demoted)

    def test_codex_tool_unwrap_and_adjacent_folding(self) -> None:
        exec_name = summarize_codex_tool(
            "exec",
            'tools.exec_command({cmd:"ls"}); tools.exec_command({cmd:"pwd"}); tools.apply_patch({});',
        )
        self.assertEqual(exec_name, "exec -> exec_command (x2), apply_patch")
        self.assertEqual(summarize_codex_tool("exec", "ALL_TOOLS.filter(Boolean)"), "exec -> ALL_TOOLS")

        js_name = summarize_codex_tool(
            "js",
            json.dumps({"code": "await cua.getState();", "title": "检查浏览器状态"}),
        )
        self.assertEqual(js_name, "js -> 检查浏览器状态")

        js_cua = summarize_codex_tool(
            "js",
            json.dumps({"code": "await cua.getState(); await cua.click();"}),
        )
        self.assertEqual(js_cua, "js -> cua.getState, cua.click")

        self.assertEqual(
            summarize_codex_tool("spawn_agent", json.dumps({"task_name": "cost_audit"})),
            "spawn_agent -> cost_audit",
        )
        self.assertEqual(
            summarize_codex_tool("send_message", json.dumps({"target": "worker_a"})),
            "send_message -> worker_a",
        )
        self.assertEqual(
            summarize_codex_tool(
                "request_user_input_async",
                json.dumps({"questions": [{"title": "是否允许访问目标文件？"}]}),
            ),
            "request_user_input_async -> 是否允许访问目标文件？",
        )
        self.assertEqual(summarize_codex_tool("sleep", '{"duration_ms": 1000}'), "sleep")
        self.assertEqual(summarize_codex_tool("wait_agent", '{"timeout_ms": 5000}'), "wait_agent")

        folded = fold_adjacent_tool_names(
            ["terminal", "terminal", "terminal", "read_file", "exec -> exec_command (x2)", "exec -> exec_command (x2)"]
        )
        self.assertEqual(
            folded,
            ["terminal (x3)", "read_file", "exec -> exec_command (x2) [x2]"],
        )


class TestSyncEngine(unittest.TestCase):
    def _make_meta(
        self,
        *,
        agent: str = "codex",
        source: str = "vscode",
        sid: str = "01a15d43-517b-73b2-a809-bb8e18f7ddf9",
        project: str = "测试项目",
        title: str = "初版标题",
        created_at: dt.datetime,
        updated_at: dt.datetime,
    ) -> SessionMeta:
        return SessionMeta(
            agent=agent,
            source=source,
            session_id=sid,
            parent_session_id="",
            project=project,
            project_id="proj-1" if project else "",
            cwd="D:\\Work\\Test",
            title=title,
            created_at=created_at,
            updated_at=updated_at,
            model="gpt-5",
            locator="mock",
        )

    def test_full_export_and_idempotent_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sync_root = root / "sync"
            state_file = root / "state.json"

            t0 = dt.datetime(2026, 12, 1, 10, 0, 0, tzinfo=LOCAL_TZ)
            t1 = dt.datetime(2026, 12, 1, 10, 5, 0, tzinfo=LOCAL_TZ)
            now = t1 + dt.timedelta(seconds=2000)

            codex = _FakeAdapter("codex")
            codex.put(
                self._make_meta(created_at=t0, updated_at=t1),
                [
                    Turn(role="user", timestamp=t0, content="# 用户一级\n提问内容"),
                    Turn(
                        role="assistant",
                        timestamp=t1,
                        thinking="内部思考不应在 compact 出现",
                        tool_calls=[
                            ToolInvocation(name="exec -> exec_command", arguments="{}", output="big"),
                            ToolInvocation(name="exec -> exec_command", arguments="{}", output="big"),
                        ],
                        content="## 结论\n已完成。",
                    ),
                ],
            )
            hermes = _FakeAdapter("hermes")
            hermes.put(
                self._make_meta(
                    agent="hermes",
                    source="app",
                    sid="20261201_100000_abcdef",
                    project="",
                    title="无项目对话",
                    created_at=t0,
                    updated_at=t1,
                ),
                [Turn(role="user", timestamp=t0, content="你好")],
            )

            cfg = SyncConfig(
                machine="TestPC",
                sync_root=sync_root,
                state_path=state_file,
                idle_seconds=1200,
                detail="compact",
            )
            engine = SyncEngine(cfg, adapters=[codex, hermes])
            st1 = engine.run(now=now)
            self.assertEqual(st1.exported_new, 2)
            self.assertTrue(st1.catalog_updated)

            codex_md = sync_root / "TestPC" / "codex" / "测试项目" / "2026-12-01_初版标题_01a15d43.md"
            hermes_md = sync_root / "TestPC" / "hermes" / "2026-12-01_app_无项目对话_abcdef.md"
            cat_file = sync_root / "TestPC" / "CATALOG.jsonl"
            idx_file = sync_root / "TestPC" / "INDEX.md"
            self.assertTrue(codex_md.is_file())
            self.assertTrue(hermes_md.is_file())

            text = codex_md.read_text(encoding="utf-8")
            self.assertNotIn("内部思考不应在 compact 出现", text)
            self.assertIn("- exec -> exec_command (x2)", text)
            self.assertIn("#### 用户一级", text)
            self.assertIn("#### 结论", text)

            mtimes_before = {
                p: p.stat().st_mtime_ns for p in (codex_md, hermes_md, cat_file, idx_file, state_file)
            }
            time.sleep(0.02)

            st2 = engine.run(now=now + dt.timedelta(minutes=30))
            self.assertEqual(st2.exported_new, 0)
            self.assertEqual(st2.exported_updated, 0)
            self.assertEqual(st2.moved, 0)
            self.assertEqual(st2.skipped_unchanged, 2)
            self.assertFalse(st2.catalog_updated)
            for p, old_ns in mtimes_before.items():
                self.assertEqual(p.stat().st_mtime_ns, old_ns)

    def test_idle_window_interception_and_post_idle_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sync_root = root / "sync"
            state_file = root / "state.json"

            t0 = dt.datetime(2026, 12, 3, 12, 0, 0, tzinfo=LOCAL_TZ)
            t1 = dt.datetime(2026, 12, 3, 12, 5, 0, tzinfo=LOCAL_TZ)

            adapter = _FakeAdapter("antigravity")
            adapter.put(
                self._make_meta(
                    agent="antigravity",
                    source="antigravity",
                    sid="77485102-ee8b-44f9-bceb-eb7116ba09d3",
                    title="活跃会话",
                    created_at=t0,
                    updated_at=t1,
                ),
                [Turn(role="user", timestamp=t0, content="第一问")],
            )
            cfg = SyncConfig(machine="TestPC", sync_root=sync_root, state_path=state_file, idle_seconds=1200)
            engine = SyncEngine(cfg, adapters=[adapter])

            # 600s < 1200s -> intercepted
            st_active = engine.run(now=t1 + dt.timedelta(seconds=600))
            self.assertEqual(st_active.skipped_active, 1)
            self.assertEqual(st_active.exported_new, 0)
            target = sync_root / "TestPC" / "antigravity" / "测试项目" / "2026-12-03_活跃会话_77485102.md"
            self.assertFalse(target.exists())

            # 1205s >= 1200s -> exported
            st_ready = engine.run(now=t1 + dt.timedelta(seconds=1205))
            self.assertEqual(st_ready.exported_new, 1)
            self.assertIn("第一问", target.read_text(encoding="utf-8"))

            # Update conversation -> intercepted while active, then updated once idle again
            t2 = t1 + dt.timedelta(seconds=1500)
            adapter.put(
                self._make_meta(
                    agent="antigravity",
                    source="antigravity",
                    sid="77485102-ee8b-44f9-bceb-eb7116ba09d3",
                    title="活跃会话",
                    created_at=t0,
                    updated_at=t2,
                ),
                [
                    Turn(role="user", timestamp=t0, content="第一问"),
                    Turn(role="assistant", timestamp=t2, content="第二轮补充"),
                ],
            )
            st_mid = engine.run(now=t2 + dt.timedelta(seconds=300))
            self.assertEqual(st_mid.skipped_active, 1)
            self.assertNotIn("第二轮补充", target.read_text(encoding="utf-8"))

            st_upd = engine.run(now=t2 + dt.timedelta(seconds=1201))
            self.assertEqual(st_upd.exported_updated, 1)
            self.assertIn("第二轮补充", target.read_text(encoding="utf-8"))

    def test_rename_and_project_move_cleans_old_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sync_root = root / "sync"
            state_file = root / "state.json"
            t0 = dt.datetime(2026, 12, 1, 9, 0, 0, tzinfo=LOCAL_TZ)
            sid = "963b5270-15c6-4b70-883f-383daf76bed2"

            adapter = _FakeAdapter("codex")
            adapter.put(
                self._make_meta(sid=sid, project="", title="草稿", created_at=t0, updated_at=t0),
                [Turn(role="user", timestamp=t0, content="讨论内容")],
            )
            engine = SyncEngine(
                SyncConfig(machine="TestPC", sync_root=sync_root, state_path=state_file, ignore_idle=True),
                adapters=[adapter],
            )
            engine.run(now=t0 + dt.timedelta(hours=1))
            path_v1 = sync_root / "TestPC" / "codex" / "2026-12-01_草稿_963b5270.md"
            self.assertTrue(path_v1.is_file())

            # Move into 项目A
            adapter.put(
                self._make_meta(sid=sid, project="项目A", title="草稿", created_at=t0, updated_at=t0),
                [Turn(role="user", timestamp=t0, content="讨论内容")],
            )
            st2 = engine.run(now=t0 + dt.timedelta(hours=2))
            path_v2 = sync_root / "TestPC" / "codex" / "项目A" / "2026-12-01_草稿_963b5270.md"
            self.assertEqual(st2.moved, 1)
            self.assertFalse(path_v1.exists())
            self.assertTrue(path_v2.is_file())

            # Rename and move into 项目B
            adapter.put(
                self._make_meta(sid=sid, project="项目B", title="正式定稿", created_at=t0, updated_at=t0),
                [Turn(role="user", timestamp=t0, content="讨论内容")],
            )
            st3 = engine.run(now=t0 + dt.timedelta(hours=3))
            path_v3 = sync_root / "TestPC" / "codex" / "项目B" / "2026-12-01_正式定稿_963b5270.md"
            self.assertEqual(st3.moved, 1)
            self.assertFalse(path_v2.exists())
            self.assertFalse((sync_root / "TestPC" / "codex" / "项目A").exists())
            self.assertTrue(path_v3.is_file())

            cat_lines = (sync_root / "TestPC" / "CATALOG.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(cat_lines), 1)
            rec = json.loads(cat_lines[0])
            self.assertEqual(rec["rel_path"], "codex/项目B/2026-12-01_正式定稿_963b5270.md")

    def test_manual_full_export_mode(self) -> None:
        t0 = dt.datetime(2026, 12, 1, 9, 0, 0, tzinfo=LOCAL_TZ)
        meta = self._make_meta(created_at=t0, updated_at=t0)
        sess = NormalizedSession(
            meta=meta,
            turns=[
                Turn(
                    role="assistant",
                    timestamp=t0,
                    thinking="# 内部思考标题\n推理步骤",
                    tool_calls=[
                        ToolInvocation(name="exec -> exec_command", arguments='{"cmd": "echo hi"}', output="hi\n")
                    ],
                    content="最终答复",
                )
            ],
        )
        md_full, cnt = render_markdown("TestPC", sess, t0, detail="full")
        self.assertEqual(cnt, 1)
        self.assertIn("### 思考过程", md_full)
        self.assertIn("#### 内部思考标题", md_full)
        self.assertIn("### 工具调用: exec -> exec_command", md_full)
        self.assertIn("**参数：**", md_full)
        self.assertIn("**输出：**", md_full)

    def test_hermes_filters_legacy_subagents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hdir = Path(tmp)
            sdb = hdir / "state.db"
            con = sqlite3.connect(sdb)
            con.execute(
                """
                CREATE TABLE sessions (
                    id TEXT PRIMARY KEY, source TEXT, title TEXT, cwd TEXT, model TEXT,
                    parent_session_id TEXT, started_at REAL, ended_at REAL,
                    last_activity_at REAL, message_count INTEGER
                )
                """
            )
            con.execute(
                "INSERT INTO sessions VALUES ('s_keep', 'desktop', '正常对话', '', 'm', NULL, 1700000000, 1700000010, 1700000010, 2)"
            )
            con.execute(
                "INSERT INTO sessions VALUES ('s_parent', 'desktop', '普通标题但有父会话', '', 'm', 's_keep', 1700000000, 1700000010, 1700000010, 2)"
            )
            con.execute(
                "INSERT INTO sessions VALUES ('s_title', 'desktop', 'Subagent: 旧子代理', '', 'm', '', 1700000000, 1700000010, 1700000010, 2)"
            )
            con.commit()
            con.close()

            metas = HermesAdapter(hermes_dir=hdir).list_sessions()
            self.assertEqual([m.session_id for m in metas], ["s_keep"])

    def test_codex_filters_extended_injected_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp)
            rollout = cdir / "rollout.jsonl"
            lines = [
                json.dumps(
                    {
                        "timestamp": "2026-12-01T10:00:00Z",
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "<recommended_plugins>\n- Foo\n</recommended_plugins>"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-01T10:00:01Z",
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": '<codex_internal_context source="goal">\nctx\n</codex_internal_context>'}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-01T10:00:02Z",
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "<heartbeat>ping</heartbeat>"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-01T10:00:03Z",
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "<send_user_message_question_reply>用户真实选择</send_user_message_question_reply>"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-01T10:00:04Z",
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "真实提问"}],
                        },
                    }
                ),
            ]
            rollout.write_text("\n".join(lines) + "\n", encoding="utf-8")

            t0 = dt.datetime(2026, 12, 1, 10, 0, 0, tzinfo=LOCAL_TZ)
            meta = SessionMeta(
                agent="codex",
                source="vscode",
                session_id="019ff938-0000-0000-0000-000000000000",
                parent_session_id="",
                project="",
                project_id="",
                cwd="",
                title="测试注入清洗",
                created_at=t0,
                updated_at=t0,
                locator=str(rollout),
            )
            sess = CodexAdapter(codex_dir=cdir).load_session(meta)
            assert sess is not None
            contents = [t.content for t in sess.turns]
            self.assertEqual(
                contents,
                [
                    "<send_user_message_question_reply>用户真实选择</send_user_message_question_reply>",
                    "真实提问",
                ],
            )

    def test_prunes_newly_excluded_sessions_and_rerenders_on_version_bump(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sync_root = root / "sync"
            state_file = root / "state.json"
            t0 = dt.datetime(2026, 12, 1, 9, 0, 0, tzinfo=LOCAL_TZ)

            adapter = _FakeAdapter("hermes")
            adapter.put(
                self._make_meta(agent="hermes", source="app", sid="keep_1", project="", title="保留", created_at=t0, updated_at=t0),
                [Turn(role="user", timestamp=t0, content="正常问题")],
            )
            adapter.put(
                self._make_meta(agent="hermes", source="app", sid="drop_1", project="旧项目", title="Subagent: 旧任务", created_at=t0, updated_at=t0),
                [Turn(role="user", timestamp=t0, content="子任务")],
            )
            engine = SyncEngine(
                SyncConfig(machine="TestPC", sync_root=sync_root, state_path=state_file, ignore_idle=True),
                adapters=[adapter],
            )
            st1 = engine.run(now=t0 + dt.timedelta(hours=1))
            self.assertEqual(st1.exported_new, 2)
            dropped_md = sync_root / "TestPC" / "hermes" / "旧项目" / "2026-12-01_app_Subagent_ 旧任务_drop1.md"
            self.assertTrue(dropped_md.is_file())

            # Simulate old state entry missing renderer_version & drop_1 filtered out by adapter
            del adapter.sessions["drop_1"]
            store = SyncStateStore(state_file)
            store.entries["hermes:keep_1"]["renderer_version"] = RENDERER_VERSION - 1
            store.save()

            st2 = engine.run(now=t0 + dt.timedelta(hours=2))
            self.assertEqual(st2.removed, 1)
            self.assertEqual(st2.exported_updated, 1)
            self.assertFalse(dropped_md.exists())
            self.assertFalse((sync_root / "TestPC" / "hermes" / "旧项目").exists())

            cat_lines = (sync_root / "TestPC" / "CATALOG.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(cat_lines), 1)
            self.assertEqual(json.loads(cat_lines[0])["session_id"], "keep_1")

    def test_assistant_turn_start_end_timestamp_rendering(self) -> None:
        t_user = dt.datetime(2026, 12, 5, 23, 58, 0, tzinfo=LOCAL_TZ)
        t_same = dt.datetime(2026, 12, 5, 14, 1, 2, tzinfo=LOCAL_TZ)
        t_same_end = dt.datetime(2026, 12, 5, 14, 3, 18, tzinfo=LOCAL_TZ)
        t_mid_start = dt.datetime(2026, 12, 5, 23, 59, 10, tzinfo=LOCAL_TZ)
        t_mid_end = dt.datetime(2026, 12, 6, 0, 1, 22, tzinfo=LOCAL_TZ)

        meta = self._make_meta(title="起止时间测试", created_at=t_same, updated_at=t_mid_end)
        sess = NormalizedSession(
            meta=meta,
            turns=[
                Turn(role="user", timestamp=t_user, end_timestamp=t_same_end, content="用户问题"),
                Turn(role="assistant", timestamp=t_same, end_timestamp=t_same_end, content="同日跨秒回复"),
                Turn(role="assistant", timestamp=t_same, end_timestamp=t_same, content="同秒完成回复"),
                Turn(role="assistant", timestamp=t_mid_start, end_timestamp=t_mid_end, content="跨午夜回复"),
                Turn(role="assistant", timestamp=None, end_timestamp=None, content="网页历史归档"),
            ],
        )
        md_text, count = render_markdown("TestPC", sess, t_mid_end, detail="compact")
        self.assertEqual(count, 5)
        self.assertIn("## 轮次 1 · 用户 (2026-12-05 23:58:00)", md_text)
        self.assertIn("## 轮次 2 · 智能体 (2026-12-05 14:01:02 - 14:03:18)", md_text)
        self.assertIn("## 轮次 3 · 智能体 (2026-12-05 14:01:02)", md_text)
        self.assertIn("## 轮次 4 · 智能体 (2026-12-05 23:59:10 - 2026-12-06 00:01:22)", md_text)
        self.assertIn("## 轮次 5 · 智能体 (未知时间)", md_text)

    def test_adapters_capture_assistant_end_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Antigravity
            cid = "agy-ts-1"
            gdir = root / "gemini"
            log_path = gdir / "antigravity" / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            agy_lines = [
                {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-05T06:00:00Z", "content": "<USER_REQUEST>开始</USER_REQUEST>"},
                {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-05T06:00:05Z", "tool_calls": [{"name": "read_file", "args": {"path": "a.py"}}]},
                {"source": "MODEL", "type": "GENERIC", "created_at": "2026-12-05T06:01:12Z", "content": "ok"},
                {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-05T06:02:18Z", "content": "完成"},
            ]
            log_path.write_text("\n".join(json.dumps(x) for x in agy_lines) + "\n", encoding="utf-8")
            t_base = dt.datetime(2026, 12, 5, 14, 0, 0, tzinfo=LOCAL_TZ)
            agy_meta = self._make_meta(agent="antigravity", source="antigravity", sid=cid, created_at=t_base, updated_at=t_base)
            agy_meta.locator = str(log_path)
            agy_sess = AntigravityAdapter(gemini_dir=gdir).load_session(agy_meta)
            assert agy_sess is not None
            self.assertEqual(len(agy_sess.turns), 2)
            self.assertEqual(
                agy_sess.turns[1].timestamp,
                dt.datetime(2026, 12, 5, 14, 0, 5, tzinfo=LOCAL_TZ),
            )
            self.assertEqual(
                agy_sess.turns[1].end_timestamp,
                dt.datetime(2026, 12, 5, 14, 2, 18, tzinfo=LOCAL_TZ),
            )

            # 2. Codex
            cdir = root / "codex"
            rollout = cdir / "rollout.jsonl"
            rollout.parent.mkdir(parents=True, exist_ok=True)
            codex_lines = [
                {"timestamp": "2026-12-05T06:10:00Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "查日志"}]}},
                {"timestamp": "2026-12-05T06:10:04Z", "type": "response_item", "payload": {"type": "function_call", "name": "exec", "arguments": "{}", "call_id": "c1"}},
                {"timestamp": "2026-12-05T06:11:30Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1", "output": "done"}},
                {"timestamp": "2026-12-05T06:12:45Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "已查完"}]}},
            ]
            rollout.write_text("\n".join(json.dumps(x) for x in codex_lines) + "\n", encoding="utf-8")
            codex_meta = self._make_meta(agent="codex", source="vscode", sid="cdx-ts-1", created_at=t_base, updated_at=t_base)
            codex_meta.locator = str(rollout)
            codex_sess = CodexAdapter(codex_dir=cdir).load_session(codex_meta)
            assert codex_sess is not None
            self.assertEqual(codex_sess.turns[1].timestamp, dt.datetime(2026, 12, 5, 14, 10, 4, tzinfo=LOCAL_TZ))
            self.assertEqual(codex_sess.turns[1].end_timestamp, dt.datetime(2026, 12, 5, 14, 12, 45, tzinfo=LOCAL_TZ))

            # 3. Hermes
            import sqlite3
            hdir = root / "hermes"
            hdir.mkdir(parents=True, exist_ok=True)
            sdb = hdir / "state.db"
            con = sqlite3.connect(sdb)
            con.execute(
                "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, tool_calls TEXT, tool_name TEXT, reasoning TEXT, reasoning_content TEXT, timestamp REAL, display_order INTEGER)"
            )
            con.executemany(
                "INSERT INTO messages (session_id, role, content, tool_calls, tool_name, timestamp, display_order) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    ("h-ts-1", "user", "执行检查", None, None, dt.datetime(2026, 12, 5, 6, 20, 0, tzinfo=dt.timezone.utc).timestamp(), 1),
                    ("h-ts-1", "assistant", "", '[{"id":"t1","function":{"name":"terminal","arguments":"{}"}}]', None, dt.datetime(2026, 12, 5, 6, 20, 3, tzinfo=dt.timezone.utc).timestamp(), 2),
                    ("h-ts-1", "tool", "ok", None, "terminal", dt.datetime(2026, 12, 5, 6, 20, 40, tzinfo=dt.timezone.utc).timestamp(), 3),
                    ("h-ts-1", "assistant", "全部通过", None, None, dt.datetime(2026, 12, 5, 6, 21, 55, tzinfo=dt.timezone.utc).timestamp(), 4),
                ],
            )
            con.commit()
            con.close()
            hermes_meta = self._make_meta(agent="hermes", source="app", sid="h-ts-1", created_at=t_base, updated_at=t_base)
            hermes_meta.locator = str(sdb)
            hermes_sess = HermesAdapter(hermes_dir=hdir).load_session(hermes_meta)
            assert hermes_sess is not None
            self.assertEqual(hermes_sess.turns[1].timestamp, dt.datetime(2026, 12, 5, 14, 20, 3, tzinfo=LOCAL_TZ))
            self.assertEqual(hermes_sess.turns[1].end_timestamp, dt.datetime(2026, 12, 5, 14, 21, 55, tzinfo=LOCAL_TZ))

    def test_targeted_single_session_and_latest_sync_bypass_idle_without_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sync_root = root / "sync"
            state_file = root / "state.json"

            t_old = dt.datetime(2026, 12, 1, 10, 0, 0, tzinfo=LOCAL_TZ)
            t_active_1 = dt.datetime(2026, 12, 5, 14, 50, 0, tzinfo=LOCAL_TZ)
            t_active_2 = dt.datetime(2026, 12, 5, 14, 58, 0, tzinfo=LOCAL_TZ)

            a_codex = _FakeAdapter("codex")
            a_hermes = _FakeAdapter("hermes")

            a_codex.put(
                self._make_meta(agent="codex", sid="11111111-aaaa-bbbb-cccc-000000000001", title="已归档旧会话", created_at=t_old, updated_at=t_old),
                [Turn(role="user", timestamp=t_old, content="旧问题")],
            )
            a_codex.put(
                self._make_meta(agent="codex", sid="22222222-aaaa-bbbb-cccc-000000000002", title="刚聊到一半", created_at=t_active_1, updated_at=t_active_1),
                [Turn(role="user", timestamp=t_active_1, content="进行中提问1")],
            )
            a_hermes.put(
                self._make_meta(agent="hermes", source="app", sid="33333333_hermes_latest", title="最新活跃会话", created_at=t_active_2, updated_at=t_active_2),
                [Turn(role="user", timestamp=t_active_2, content="最新提问2")],
            )

            cfg = SyncConfig(machine="TestPC", sync_root=sync_root, state_path=state_file, idle_seconds=1200)
            engine = SyncEngine(cfg, adapters=[a_codex, a_hermes])

            # Regular sync at 14:59 -> only old session exported, active ones skipped
            now = dt.datetime(2026, 12, 5, 14, 59, 0, tzinfo=LOCAL_TZ)
            st_reg = engine.run(now=now)
            self.assertEqual(st_reg.exported_new, 1)
            self.assertEqual(st_reg.skipped_active, 2)

            # Targeted --session by prefix: bypasses idle, keeps old session intact
            st_one = engine.run(now=now, session_filter="22222222")
            self.assertEqual(st_one.discovered, 1)
            self.assertEqual(st_one.exported_new, 1)
            self.assertEqual(st_one.removed, 0)
            self.assertEqual(len(st_one.synced_sessions), 1)
            self.assertEqual(st_one.synced_sessions[0]["session_id"], "22222222-aaaa-bbbb-cccc-000000000002")

            old_md = sync_root / "TestPC" / "codex" / "测试项目" / "2026-12-01_已归档旧会话_11111111.md"
            one_md = sync_root / "TestPC" / "codex" / "测试项目" / "2026-12-05_刚聊到一半_22222222.md"
            self.assertTrue(old_md.is_file())
            self.assertTrue(one_md.is_file())

            # Targeted --latest: picks hermes session (14:58), keeps both codex sessions in catalog
            st_lat = engine.run(now=now, latest_only=True)
            self.assertEqual(st_lat.exported_new, 1)
            self.assertEqual(st_lat.removed, 0)
            self.assertEqual(st_lat.synced_sessions[0]["session_id"], "33333333_hermes_latest")

            cat_rows = [json.loads(ln) for ln in (sync_root / "TestPC" / "CATALOG.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(cat_rows), 3)
            self.assertEqual(cat_rows[0]["session_id"], "33333333_hermes_latest")

            with self.assertRaises(ValueError):
                engine.run(now=now, session_filter="nonexistent-id")
            with self.assertRaises(ValueError):
                engine.run(now=now, session_filter="2222", latest_only=True)

    def test_codex_reads_sqlite_global_state_over_stale_json_and_legacy_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Case 1: Modern Codex with both .codex-global-state.sqlite and frozen .codex-global-state.json
            cdir = root / "codex_modern"
            cdir.mkdir(parents=True, exist_ok=True)
            rollout_new = cdir / "r_new.jsonl"
            rollout_removed = cdir / "r_removed.jsonl"
            rollout_new.write_text('{"type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"hi"}]}}\n', encoding="utf-8")
            rollout_removed.write_text('{"type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"old"}]}}\n', encoding="utf-8")

            # Frozen legacy JSON lacks new project/thread, and still holds a removed assignment
            (cdir / ".codex-global-state.json").write_text(
                json.dumps(
                    {
                        "local-projects": {
                            "legacy-old": {"id": "legacy-old", "name": "过期项目"},
                        },
                        "thread-project-assignments": {
                            "tid-removed": {"projectKind": "local", "projectId": "legacy-old"},
                        },
                        "projectless-thread-ids": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # Live SQLite global state has new project and removed tid-removed from assignments
            gs_con = sqlite3.connect(cdir / ".codex-global-state.sqlite")
            gs_con.execute("CREATE TABLE settings (scope TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL)")
            gs_con.executemany(
                "INSERT INTO settings (scope, key, value) VALUES (?, ?, ?)",
                [
                    (
                        "global",
                        "local-projects",
                        json.dumps({"legacy-10": {"id": "legacy-10", "name": "10-旧名"}}, ensure_ascii=False),
                    ),
                    (
                        "global",
                        "thread-project-assignments",
                        json.dumps({"tid-new": {"projectKind": "local", "projectId": "legacy-10"}}),
                    ),
                    ("global", "projectless-thread-ids", json.dumps(["tid-removed"])),
                    (
                        "global",
                        "app-server-project-id-by-legacy-project-id-by-host",
                        json.dumps({"local:host": {"legacy-10": "app-proj-10"}}),
                    ),
                ],
            )
            gs_con.commit()
            gs_con.close()

            # state_5.sqlite has threads.project_id = NULL and authoritative project name in projects table
            st_con = sqlite3.connect(cdir / "state_5.sqlite")
            st_con.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT, metadata TEXT)")
            st_con.execute("INSERT INTO projects (id, name, metadata) VALUES (?, ?, ?)", ("app-proj-10", "10-录音转写", "{}"))
            st_con.execute(
                """
                CREATE TABLE threads (
                    id TEXT PRIMARY KEY,
                    rollout_path TEXT,
                    created_at_ms INTEGER,
                    updated_at_ms INTEGER,
                    source TEXT,
                    cwd TEXT,
                    title TEXT,
                    name TEXT,
                    model TEXT,
                    project_id TEXT,
                    attached_thread_parent_id TEXT
                )
                """
            )
            now_ms = int(dt.datetime(2026, 12, 30, 14, 0, 0, tzinfo=LOCAL_TZ).timestamp() * 1000)
            st_con.executemany(
                "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ("tid-new", str(rollout_new), now_ms, now_ms, "vscode", r"C:\work\10", "t1", "新项目会话", "gpt-6", None, None),
                    ("tid-removed", str(rollout_removed), now_ms, now_ms - 1000, "vscode", r"C:\work\old", "t2", "已移出项目会话", "gpt-6", None, None),
                ],
            )
            st_con.commit()
            st_con.close()

            metas = {m.session_id: m for m in CodexAdapter(codex_dir=cdir).list_sessions()}
            self.assertEqual(metas["tid-new"].project, "10-录音转写")
            self.assertEqual(metas["tid-new"].project_id, "legacy-10")
            # Must NOT resurrect stale assignment from frozen JSON
            self.assertEqual(metas["tid-removed"].project, "")
            self.assertEqual(metas["tid-removed"].project_id, "")

            # Case 2: Legacy Codex without .codex-global-state.sqlite falls back to .codex-global-state.json
            cdir_old = root / "codex_legacy"
            cdir_old.mkdir(parents=True, exist_ok=True)
            rollout_leg = cdir_old / "r_leg.jsonl"
            rollout_leg.write_text('{"type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"legacy"}]}}\n', encoding="utf-8")
            (cdir_old / ".codex-global-state.json").write_text(
                json.dumps(
                    {
                        "local-projects": {"lp-1": {"id": "lp-1", "name": "旧版JSON项目"}},
                        "thread-project-assignments": {"tid-leg": {"projectKind": "local", "projectId": "lp-1"}},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            st_old = sqlite3.connect(cdir_old / "state_5.sqlite")
            st_old.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT, metadata TEXT)")
            st_old.execute(
                """
                CREATE TABLE threads (
                    id TEXT PRIMARY KEY, rollout_path TEXT, created_at_ms INTEGER, updated_at_ms INTEGER,
                    source TEXT, cwd TEXT, title TEXT, name TEXT, model TEXT, project_id TEXT, attached_thread_parent_id TEXT
                )
                """
            )
            st_old.execute(
                "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("tid-leg", str(rollout_leg), now_ms, now_ms, "vscode", r"C:\work\leg", "tl", "旧版会话", "gpt-5", None, None),
            )
            st_old.commit()
            st_old.close()

            leg_metas = CodexAdapter(codex_dir=cdir_old).list_sessions()
            self.assertEqual(len(leg_metas), 1)
            self.assertEqual(leg_metas[0].project, "旧版JSON项目")


if __name__ == "__main__":
    unittest.main()
