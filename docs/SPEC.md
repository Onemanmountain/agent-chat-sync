# 数据契约与目录规范（阶段 1 冻结版）

本文档定义 `agent-chat-sync` 在归档写入阶段遵循的目录布局、文件命名、前置元数据（YAML Frontmatter）、正文排版与纯文本索引表格式。

---

## 1. 目录结构

```text
<sync_root>/
└── <machine>/                         # 例如 Workstation-A（单机独占写入子树）
    ├── CATALOG.jsonl                  # 机器可读纯文本索引表（每行一条会话 JSON）
    ├── INDEX.md                       # 人类与智能体快速浏览的 Markdown 汇总表
    ├── codex/
    │   ├── <project_name>/            # Codex 应用内定义的项目名
    │   │   └── YYYY-MM-DD_<title>_<short_id>.md
    │   └── YYYY-MM-DD_<title>_<short_id>.md      # 无项目会话直接存放在来源根目录下
    ├── hermes/
    │   ├── <project_name>/            # Hermes projects.db 中绑定的项目名
    │   │   └── YYYY-MM-DD_<source>_<title>_<short_id>.md
    │   └── YYYY-MM-DD_<source>_<title>_<short_id>.md
    └── antigravity/
        ├── <project_name>/            # ~/.gemini/config/projects/*.json 定义的项目名
        │   └── YYYY-MM-DD_<title>_<short_id>.md
        └── YYYY-MM-DD_<title>_<short_id>.md
```

### 设计约束
- **单写入者隔离**：每台电脑只写入 `<sync_root>/<machine>/` 及其下属文件（包含本机独立的 `CATALOG.jsonl` 与 `INDEX.md`），避免多台电脑同时修改共享索引文件导致网盘冲突副本。
- **无项目会话平铺规则**：不属于任何语义项目的会话直接放在 `<agent>/` 目录下，不再额外嵌套 `无项目` 子目录。

---

## 2. 文件命名规范

- **Codex / Antigravity**：`YYYY-MM-DD_<sanitized_title>_<short_id>.md`
- **Hermes**：`YYYY-MM-DD_<normalized_source>_<sanitized_title>_<short_id>.md`
  - 日期位于首位以保证时间线自然排序，归一化后的 `source` 紧随其后。
  - Hermes `source` 归一化：`desktop`、`local`、`gui` 统一归一化为 `app`；保留 `weixin`、`cli`。
  - Hermes 默认排除非人工自动化会话：`cron`、`tool`、`subagent`、`oneshot`。

### 文件名与目录名安全清洗规则
1. 将 Windows 非法路径字符 `<>:"/\|?*` 及 ASCII 控制字符替换为 `_`。
2. 连续空白合并为单个空格并去除首尾空格与末尾点号（Windows 不允许文件名或目录名以点或空格结尾）。
3. 标题截断上限为 `50` 个字符；若清洗后为空，回退为 `untitled`。
4. `<short_id>` 取会话唯一标识清洗后的前 8 个字符（保证同日同标题不重名）。

---

## 3. 统一 YAML Frontmatter 规范

每个导出的 `.md` 文件顶部必须包含以下 YAML Frontmatter（时间戳统一采用 ISO 8601 格式并保留本地时区 `+08:00`）：

```yaml
---
schema_version: 1
machine: "Workstation-A"
agent: "codex"
source: "vscode"
project: "demo-project"
project_id: "8a407659-1406-4eee-8cde-ae52c84ea7a2"
cwd: "D:\\Projects\\demo-project"
session_id: "01a22afa-9c92-76f2-b03a-db3077ec379a"
parent_session_id: ""
title: "示例会话排查"
created_at: "2026-11-30T13:43:16+08:00"
updated_at: "2026-11-30T14:15:22+08:00"
synced_at: "2026-12-03T17:30:00+08:00"
message_count: 14
model: "gpt-5"
---
```

字段说明：
- `project`：归属项目名称；无项目时为空字符串 `""`。
- `parent_session_id`：若存在父会话（例如子代理或分支会话），记录其父 ID；否则为空字符串 `""`。
- `created_at`：取会话创建日期（对应文件名中的 `YYYY-MM-DD`）。
- `updated_at`：取会话最后一次活动/修改时间（阶段 2 用于 1200 秒静默防抖与增量水位线比较）。
- `synced_at`：本次导出写入时刻。

---

## 4. 统一 Markdown 正文排版规范

系统在解析层完整保留思考过程与工具调用结构，并在渲染层支持两种详略模式（`detail`）：

### 4.1 默认归档模式（`compact`，用于日常自动同步）

面向人类日常阅读与智能体高效检索，提高正文信噪比：
- 省略 `### 思考过程`；
- 同一轮次内的全部工具调用合并至单个 `### 工具调用` 三级标题下，仅以无序列表逐条列出工具名称，不输出工具参数与工具返回详情；
- 对**相邻连续相同**的工具调用条目执行计数折叠（不打乱调用顺序，例如连续 9 次 `terminal` 折叠为 `- terminal (x9)`；若条目自身已带内部计数括号，则以 `[xN]` 区分重复轮数，例如 `- exec -> exec_command (x2) [x3]`）；
- 完整保留用户提问与智能体 `### 回复正文`。

```markdown
# <title>

## 轮次 1 · 用户 (2026-11-30 13:43:17)

<完整用户输入原文>

## 轮次 2 · 智能体 (2026-11-30 13:43:25 - 13:45:10)

### 工具调用

- exec
- read_file

### 回复正文

<完整模型回复正文>
```

注：智能体轮次当起点与终点不在同一秒时，统一渲染为 `YYYY-MM-DD HH:MM:SS - HH:MM:SS`（跨午夜时终点保留完整日期 `YYYY-MM-DD HH:MM:SS - YYYY-MM-DD HH:MM:SS`）；起止同秒时折叠为单时间戳；缺失逐轮时间戳的静态网页归档保留 `(未知时间)`。

### 4.2 手动全量模式（`full`，用于按需单次导出深挖）

供用户按会话 ID 手动单次导出指定会话以进行深度排障审计或技能复盘，完整保留 `### 思考过程` 及每次 `### 工具调用: <tool_name>` 的参数与完整输出代码块。

```markdown
## 轮次 2 · 智能体 (2026-11-30 13:43:25)

### 思考过程

<完整推理/思考文本（若存在明文）>

### 工具调用: <tool_name>

**参数：**

```json
{ ... }
```

**输出：**

```text
<完整工具返回内容>
```

### 回复正文

<完整模型回复正文>
```

### 4.3 外部引入正文 Markdown 标题降级规范

为保证整份归档文件的大纲结构不被单轮对话内部标题破坏，**1-3 级标题完全由归档器骨架独占**（`#` 会话标题、`##` 轮次、`###` 固定分区）。

所有外部引入文本（用户提问、智能体回复正文、以及 `full` 模式下的思考过程）在输出前均执行统一标题降级：
1. **围栏代码块保护**：维护围栏代码块状态机（识别 ```` ``` ```` 与 `~~~`），严格跳过代码块内部所有以 `#` 开头的注释行，不改动代码原文；
2. **最高级锁定 `####`（4 级）**：扫描段内所有围栏外标题，计算该段文本的最高标题级别 `min_level`，令偏移量 `delta = max(0, 4 - min_level)`，将原标题统一顺延平移；
3. **6 级上限与超限转加粗**：标准 Markdown 支持 `1-6` 级标题（`#` 到 `######`），平移后落在 `4-6` 级的标题保留为 `####` 至 `######`；超过 6 级的标题自动降级为加粗文本 `**标题内容**`。

---

## 5. 纯文本目录索引表契约

### 5.1 `CATALOG.jsonl`
位于 `<sync_root>/<machine>/CATALOG.jsonl`，按 `updated_at` 倒序排列，每行一条紧凑 JSON：

```json
{"date": "2026-11-30", "created_at": "2026-11-30T13:43:16+08:00", "updated_at": "2026-11-30T14:15:22+08:00", "machine": "Workstation-A", "agent": "codex", "source": "vscode", "project": "demo-project", "title": "示例会话排查", "session_id": "01a22afa-9c92-76f2-b03a-db3077ec379a", "parent_session_id": "", "message_count": 14, "rel_path": "codex/demo-project/2026-11-30_示例会话排查_01a22afa.md"}
```

### 5.2 `INDEX.md`
位于 `<sync_root>/<machine>/INDEX.md`，按 `updated_at` 倒序排列的 Markdown 表格，列包括：`日期`、`来源`、`项目`、`标题`、`消息数`、`更新时间`、`相对路径`。

---

## 6. 三源字段映射与过滤基线

同步根目录通过本地配置文件指定（例如 `C:\Users\yourname\Nutstore\1\Agents Chats`）。

1. **Antigravity**
   - 项目表：`~/.gemini/config/projects/*.json`（读取 `id` 与 `name`，包含无绑定目录的语义项目与 `sidecar` 项目）。
   - 会话索引：`~/.gemini/antigravity/conversation_summaries.db`（表 `conversation_summaries`）。
   - 对话正文：`~/.gemini/antigravity/brain/<id>/.system_generated/logs/`，优先 `transcript_full.jsonl`，缺失时回退 `transcript.jsonl`。
   - 过滤：默认排除 `parent_conversation_id` 非空的子代理会话，仅同步主会话；跳过缺失正文文件的空/损坏会话。
2. **Codex**
   - 主目录表与线程状态：`~/.codex/state_*.sqlite`（优先选用最高版本号如 `state_5.sqlite`）的 `threads` 与 `projects` 表。
   - 项目映射：优先读取 `~/.codex/.codex-global-state.sqlite`（`settings` 表 `scope='global'`），旧版缺失该库时回退 `~/.codex/.codex-global-state.json`，结合 `state_*.sqlite` 的 `projects` 表及 `app-server-project-id-by-legacy-project-id-by-host` 映射，按 `threads.project_id` / `thread-project-assignments[thread_id]` 解析逻辑项目名。
   - 辅助云端目录对照：只读 `~/.codex/sqlite/codex.db` 的 `local_thread_catalog`；本地无 rollout 记录文件的纯云端 `chatgpt` 条目直接跳过不导出。
   - 会话正文：支持读取 `.jsonl` 与 Zstandard 压缩的 `.jsonl.zst`（解压策略：`compression.zstd` -> `zstandard` -> `zstd` CLI）。
   - 工具调用解包：按载荷语义分层解包 Codex 外层封装工具：
     - `exec`：提取脚本内的 `tools.<name>(...)` 真实调用名（例如 `exec -> exec_command (x2), apply_patch`）或 `ALL_TOOLS`；
     - `js`：优先提取 JSON `title`（最多 60 字），缺失时回退提取 `cua.<method>`；
     - `spawn_agent` / `send_message` / `followup_task` / `interrupt_agent`：提取 `task_name` 或 `target` 目标名；
     - `request_user_input_async`：提取 `questions[0].title` 摘要（最多 50 字）；
     - `sleep` / `wait` / `wait_agent` / `list_agents`：保持原名不解包。
   - 过滤：剔除 `source` 为 `subagent` 对象的内部子线程（包含 `guardian` 审批评审线程与 `thread_spawn` 子代理线程）；跳过 `# AGENTS.md instructions` / `<environment_context>` / `<permissions` / `<INSTRUCTIONS>` / `<external_codex_apps_open_page>` / `<recommended_plugins>` / `<codex_internal_context` / `<heartbeat>` / `<in-app-browser-context` / `<turn_aborted>` 伪用户输入（保留 `<send_user_message_question_reply>` 用户交互答复）及密文 `encrypted_content` 载荷（`compaction` / 无明文 `summary` 的 `reasoning`）。
3. **Hermes Agent**
   - 项目映射：`%LOCALAPPDATA%\hermes\projects.db`（Windows）或 `~/.hermes/projects.db` 的 `projects` 与 `project_folders` 表，按会话 `cwd` 归一化路径做最长前缀匹配。
   - 会话与消息：`state.db` 的 `sessions` 与 `messages` 表。
   - 过滤：按 `source` 排除 `cron`、`tool`、`subagent`、`oneshot`，同时排除 `parent_session_id` 非空或标题以 `Subagent:` 开头的历史子代理会话，仅保留人工交互主会话（`desktop`/`local`/`gui`/`weixin`/`cli`）。
