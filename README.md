# agent-chat-sync

[![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-red.svg)](LICENSE)

轻量、跨设备、纯 Python 标准库为主的多智能体对话记录增量归档与同步工具，面向 **Codex**、**Hermes Agent** 与 **Google Antigravity**。

## 设计目标

- **写入端零冲突**：按 `<同步根目录>/<设备名>/<智能体>/<原生项目名或无项目>/` 隔离写入，每台电脑仅维护自己的目录子树与索引清单，天然兼容坚果云（Nutstore）、Syncthing、OneDrive 等网盘同步。
- **语义项目还原**：优先读取各智能体内部定义的逻辑项目名称（支持未绑定本地路径的纯语义项目），而非机械依赖工作目录名。
- **高保真与双详略模式**：默认以可读性优先的 `compact` 模式同步（省略思考过程、工具调用合并列出并折叠相邻重复项、外部标题统一降级至 `####` 起），同时支持按会话编号手动执行 `--detail full` 单次全量导出。
- **增量水位线与静默防抖**：默认仅同步静默超过 `1200` 秒（20 分钟）的会话；支持会话改名与跨项目移动自动清理旧路径副本；全部文件写操作采用同目录临时文件原子替换。
- **面向智能体检索**：每台设备独立维护纯文本目录索引表（`CATALOG.jsonl` 与 `INDEX.md`），便于由智能体跨会话动态检索与聚合讨论脉络（见 [检索规范](docs/AGENT_RETRIEVAL_GUIDE.md)）。
- **近零依赖**：核心逻辑使用 Python 3 标准库（`sqlite3`、`json`、`pathlib`、`datetime`、`re` 等）；Python 3.14+ 完全零外部依赖，Python 3.13 及以下若需解压 Codex 历史 `.jsonl.zst` 压缩会话，需安装 `zstandard` 或确保系统具备 `zstd` 命令行工具。

## 项目结构

```text
agent-chat-sync/
├── config.example.json            # 多机配置模板
├── docs/
│   ├── SPEC.md                    # 数据契约与目录规范
│   ├── MULTI_MACHINE_SETUP.md     # 多台电脑部署与复用指南
│   └── AGENT_RETRIEVAL_GUIDE.md   # 智能体跨机检索规范
├── scripts/
│   ├── import_web_archive.py      # 历史网页对话一次性导入器（ChatGPT / Gemini / 元宝）
│   ├── probe_phase1.py            # 阶段 1 只读解析探针与样本生成器
│   ├── run_silent.pyw             # 无窗口后台静默运行器（带文件锁与滚动日志）
│   └── install_windows_task.ps1   # Windows 任务计划程序一键注册脚本
├── src/agent_chat_sync/
│   ├── adapters/                  # 三源只读适配器（两阶段懒加载）
│   ├── catalog.py                 # 单机 CATALOG.jsonl 与 INDEX.md 原子写入
│   ├── cli.py                     # sync / export / status 命令行入口
│   ├── config.py                  # 配置模型与 JSON 加载
│   ├── models.py                  # 标准化数据模型与同步统计
│   ├── renderer.py                # 统一 Markdown 渲染与路径构造
│   ├── state.py                   # 本地水位线状态存储
│   ├── sync_engine.py             # 增量同步核心引擎
│   └── utils.py                   # 只读 SQLite、标题降级、Zstd 解压、原子写
└── tests/test_sync_engine.py      # 回归测试套件
```

## 快速用法

```powershell
# 1. 运行自动化测试
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v

# 2. 增量同步（默认 1200 秒静默阈值，compact 模式）
python -m agent_chat_sync sync --config "$env:USERPROFILE\.config\agent-chat-sync\config.json" --json

# 2a. 立即同步全部活跃会话（绕过 1200 秒静默阈值并更新 CATALOG.jsonl / INDEX.md）
python -m agent_chat_sync sync --config "$env:USERPROFILE\.config\agent-chat-sync\config.json" --ignore-idle

# 2b. 仅立即同步指定会话（支持完整 session_id、前缀或 8 位短 ID）或最近活跃的 1 条会话
python -m agent_chat_sync sync --config "$env:USERPROFILE\.config\agent-chat-sync\config.json" --session 01a22afa
python -m agent_chat_sync sync --config "$env:USERPROFILE\.config\agent-chat-sync\config.json" --latest

# 3. 手动按会话编号（或前缀）单次导出完整版（含思考过程与工具参数/输出）
python -m agent_chat_sync export --session 01a22afa --detail full --machine Workstation-A

# 4. 查看本地水位线状态
python -m agent_chat_sync status

# 5. 注册 Windows 后台静默定时任务（登录后触发 + 每 30 分钟重复）
powershell -ExecutionPolicy Bypass -File scripts\install_windows_task.ps1 -RunNow

# 6. 一次性导入历史网页对话（ChatGPT HTML / Gemini HTML & MD / 元宝 MD，不复制二进制附件）
python scripts\import_web_archive.py --source-dir "<网页导出目录>" --out-root "<同步根目录>" --machine Web-Archive --detail compact
```

更多多机配置说明见 [多台电脑部署指南](docs/MULTI_MACHINE_SETUP.md)。

## 三阶段路线图

1. **阶段 1（已完成）**：三源只读解析探针与数据契约冻结（[docs/SPEC.md](docs/SPEC.md)）。
2. **阶段 2（已完成）**：模块化增量同步引擎开发与本地测试目录端到端验证。
3. **阶段 3（已完成本机投产）**：坚果云真实目录接入、Windows 任务计划程序静默自动化与多机部署体系搭建。

## 许可证

本项目采用 [MIT + No Capture License (MITNC-1.1)](LICENSE)（`LicenseRef-MITNC-1.1`，源码可用许可）。
