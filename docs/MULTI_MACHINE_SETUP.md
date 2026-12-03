# 多台电脑部署与复用指南

多台电脑共用同一套 `agent-chat-sync` 仓库代码，各自仅维护一份本机配置文件（`config.json`）和水位线状态文件（`state.json`），并将各自结果写入坚果云同步目录下的独立 `<设备名>` 子目录，从架构上彻底杜绝跨机写冲突。

---

## 1. 前置环境检查

1. **Python 3.11+**：Windows 下建议安装标准 Python 或 Anaconda（确保 `pythonw.exe` 可用，用于后台无弹窗执行）。
2. **Codex `.jsonl.zst` 历史压缩会话支持**：
   - **Python 3.14+**：标准库自带 `compression.zstd`，无需安装任何包。
   - **Python 3.11 - 3.13**：若本机存在 `.jsonl.zst` 压缩的历史会话，请任选其一安装：
     ```powershell
     pip install zstandard
     ```
     或确保系统 `PATH` 中存在 `zstd` 命令行工具。
3. **坚果云同步目录就绪**：确保本机坚果云客户端已将目标共享目录（例如 `C:\Users\<用户名>\Nutstore\1\Agents Chats`）开启本地同步。

---

## 2. 在新电脑上部署（以 `Home-Desktop` 为例）

### 第 1 步：获取代码仓库
```powershell
git clone <你的仓库地址> D:\Documents\Git-Projects\agent-chat-sync
cd D:\Documents\Git-Projects\agent-chat-sync
```
*(也可以将该仓库放在非坚果云同步路径下的任意位置，只需后续每台电脑同步代码即可。)*

### 第 2 步：创建本机专属配置文件
将仓库根目录下的 [config.example.json](../config.example.json) 复制为本机用户目录配置（**切勿提交到 Git**）：

- **路径**：`%USERPROFILE%\.config\agent-chat-sync\config.json`
- **内容示例**：
```json
{
  "machine": "Home-Desktop",
  "sync_root": "C:\\Users\\yourname\\Nutstore\\1\\Agents Chats",
  "state_path": "C:\\Users\\yourname\\.config\\agent-chat-sync\\state.json",
  "idle_seconds": 1200,
  "detail": "compact",
  "enabled_agents": [
    "antigravity",
    "codex",
    "hermes"
  ]
}
```
> 注意：请将 `sync_root` 与 `state_path` 改为该电脑上的真实路径；如果某台电脑未安装其中某个智能体，保持默认列表或从 `enabled_agents` 中移除均可（不存在的源会被安全跳过）。

### 第 3 步：手动试跑一次验证输出
```powershell
python scripts\run_silent.pyw --config "$env:USERPROFILE\.config\agent-chat-sync\config.json"
Get-Content "$env:USERPROFILE\.config\agent-chat-sync\sync.log" -Tail 10
```
确认日志末尾输出 `OK machine=Home-Desktop ... errors=0`，并在坚果云同步目录下确认已生成 `<设备名>\CATALOG.jsonl` 与 `<设备名>\INDEX.md`。

### 第 4 步：注册 Windows 定时静默任务
```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_windows_task.ps1 -RunNow
```
该命令会自动完成以下配置：
- 注册名为 `AgentChatSync` 的系统计划任务；
- **开机登录后触发**：登录桌面延迟 30 秒自动执行一次（等待坚果云客户端拉起）；
- **周期静默增量同步**：每 30 分钟由 `pythonw.exe` 无弹窗后台运行一次，带文件锁防重入与 `2 MB` 滚动日志；
- 如需卸载定时任务，可执行：`powershell -ExecutionPolicy Bypass -File scripts\install_windows_task.ps1 -Uninstall`。
