# agy-telegram

Antigravity CLI（`agy`）的独立 Telegram Bot 桥接子项目。通过 `agy acp` 常驻协议将本地项目、会话与工作流安全映射到 Telegram 群组 Topics 与控制面板，同时支持多模态交互、实时进度追踪、并发旁路提问与受控文件传输。

---

## 核心特性

- **Topic 级项目与会话隔离**：每个 Telegram 群组 Topic 独立绑定本地项目与 `agy` 会话（禁止多 Topic 绑定同一会话）。
- **ACP 常驻长连接**：支持 `agent_message_chunk` 流式输出、`agent_thought_chunk` 思考摘要、`plan` 任务阶段卡片、工具执行进度与内联权限审批（含「本会话自动通过」与 `settings.json` 白名单放行）。
- **Telegram HTML 渲染与内联分页**：基于 `markdown-it-py` 渲染加粗、代码块、表格卡片与引用块；超长回复、`/diff` 与 `/last` 支持单条消息内联翻页，并可一键导出 `.md` 文件。
- **并发与队列控制**：
  - `/btw <问题>` 支持与主任务并发执行，不写入主会话历史；
  - 主任务执行期间发送新消息，可选择「⚡ 中断并发送」或「🕒 完成后发送」，并支持按栈序（LIFO）逐一取消排队（`🗑 取消最新排队`）。
- **多模态与受控文件传输**：
  - 支持直接发图（原生 base64 `image` 块直传 ACP）与语音消息转写（STT）；
  - `/send <路径或关键字>` 支持直接从当前绑定项目内安全下载文件到 Telegram（不经过 AI，严格防止路径穿越与软链接逃逸）。

---

## 部署指南

### 方式一：通过主仓库 `install.sh` 一键部署（推荐）

在仓库根目录执行安装脚本并附带 `--with-telegram` 参数，会自动安装依赖并注册 `systemd --user` 托管服务：

```bash
cd /work/Projects/agy-cli
./install.sh --with-telegram   # 或通过 AGY_TELEGRAM_DIR 指定同级目录
```

### 方式二：手动配置与 `systemd --user` 托管

1. **创建 Bot**：在 Telegram 中向 `@BotFather` 发送 `/newbot` 获取 `botToken`；建议新建私有群并开启 **Topics**，将 Bot 拉入群并设为管理员（授予「删除消息」权限以启用自动清理）。
2. **安装依赖**（Python >= 3.11）：
   ```bash
   cd /work/Projects/agy-telegram
   pip install -e .
   ```
3. **准备配置文件**：
   ```bash
   mkdir -p ~/.config/agy-telegram
   cp /work/Projects/agy-telegram/config.example.json ~/.config/agy-telegram/config.json
   chmod 600 ~/.config/agy-telegram/config.json
   ```
   > 本地开发目录中的 `config.json` 已被 `.gitignore` 忽略，切勿提交包含 `botToken` 的真实配置。
4. **配置 `systemd --user` 服务**（模板见 `deploy/agy-telegram.service`）：
   ```bash
   mkdir -p ~/.config/systemd/user
   sed -e "s|__REPO_DIR__|/work/Projects/agy-cli|g" \
       -e "s|__PYTHON_BIN__|$(which python3)|g" \
       /work/Projects/agy-telegram/deploy/agy-telegram.service \
       > ~/.config/systemd/user/agy-telegram.service
   systemctl --user daemon-reload
   systemctl --user enable --now agy-telegram.service
   ```
5. **常用运维命令**：
   ```bash
   systemctl --user status agy-telegram.service       # 查看运行状态
   systemctl --user restart agy-telegram.service      # 重启服务（服务模板已带 --replace 平滑接管锁）
   journalctl --user -u agy-telegram.service -f       # 实时查看服务日志
   ```

### 方式三：前台手动启动（调试）

```bash
cd /work/Projects/agy-telegram
PYTHONPATH=src python3 -B -m agy_telegram --replace
```

可通过环境变量 `AGY_TG_CONFIG` 指定自定义配置文件路径（默认读取 `~/.config/agy-telegram/config.json`）。

---

## 配置说明（`config.example.json`）

```json
{
  "botToken": "YOUR_TELEGRAM_BOT_TOKEN",
  "allowUserIds": [123456789],
  "allowedChatIds": [-1005968583346],
  "commandOnlyChatIds": ["-1005968583346:0", "-1005968583346:1"],
  "projectRoots": ["/work/Projects", "/vault/Projects"],
  "stateFile": "~/.config/agy-telegram/topics.json",
  "autoDeleteFile": "~/.config/agy-telegram/auto_delete.json",
  "autoDeleteChats": {
    "-1005968583346:0": 600,
    "-1005968583346:1": 600
  },
  "commandAutoDeleteSeconds": 600,
  "pollTimeoutSeconds": 30
}
```

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `botToken` | `string` | Telegram Bot Token（必填） |
| `allowUserIds` | `int[]` / `string[]` | 允许操作 Bot 的 Telegram `user_id` 白名单；为空时所有用户仅允许调用 `/whoami` |
| `allowedChatIds` | `int[]` | 允许访问 Bot 的群组/会话 `chat_id` 白名单。**强烈建议填写目标群组 ID**（如 `[-1005968583346]`），留空则允许白名单用户私聊或从任意群访问 |
| `commandOnlyChatIds` | `string[]` | 仅命令交互范围，支持整群 `"<chat_id>"` 或指定 Topic `"<chat_id>:<topic_id>"`（例如限制主群频道 `:0`/`:1` 仅查状态，不影响同群其他 Topic 正常对话） |
| `projectRoots` | `string[]` | 受控项目扫描根目录（默认 `["/work/Projects", "/vault/Projects"]`） |
| `stateFile` | `string` | Topic 与项目/会话绑定持久化文件（默认 `~/.config/agy-telegram/topics.json`） |
| `autoDeleteFile` | `string` | 定时清理队列持久化文件（默认 `~/.config/agy-telegram/auto_delete.json`） |
| `autoDeleteChats` | `object` | 按 `<chat_id>` 或 `<chat_id>:<topic_id>` 配置全量消息自动删除秒数，如 `{"-1005968583346:0": 600}` |
| `commandAutoDeleteSeconds` | `int` | 与 Bot 的命令/控制面板交互消息自动删除秒数（默认 `1800`，设为 `0` 关闭；正常 AI 对话与授权确认不受影响） |
| `pollTimeoutSeconds` | `int` | Telegram 长轮询超时时间（5～60 秒，默认 `30`） |

> 首次部署若不确定 ID，可先将 `allowUserIds` 设为 `[]`、临时放开 `allowedChatIds` 启动 Bot，在目标群中发送 `/whoami` 获取 `user_id`、`chat_id`、`topic_id` 后填回配置文件并重启。

---

## 使用与命令说明

### 交互面板与快捷入口
- 每条消息底部均附带紧凑的 **`📋 主菜单`** 按钮，点击即可打开完整控制面板（包含项目管理、会话管理、Git 变更、模型/思考强度/执行模式/沙箱开关、配额查询、环境信息、文件下载与高危操作二级菜单）。
- 处于「🤖 模型与模式设置」面板时，可直接切换 **模型**、**思考强度**、**执行模式**（`auto` / `accept-edits` / `plan`）以及 **📦 终端沙箱（`--sandbox`）** 热切换开关。

### 完整命令列表

| 命令 | 参数/用法 | 说明 |
| :--- | :--- | :--- |
| `/menu` | 无 | 打开内联控制面板 |
| `/help` | 无 | 查看使用说明与命令速查 |
| `/proj` | `[-a] [关键字]` | 查看本地项目与会话树，并提供一键绑定按钮（`-a` 含空会话） |
| `/bind` | `<项目名>` | 直接将当前 Topic 绑定至指定项目 |
| `/resume` | 无 | 分页浏览并切换当前项目的历史会话 |
| `/new` | `[会话名称]` | 创建并切换到新会话（不带参数时进入输入名称状态） |
| `/cancel` | 无 | 取消当前「新建会话」等待输入名称的状态 |
| `/status` | 无 | 查看当前项目绑定、模型参数与运行状态（含 `🆔 会话 ID` 入口） |
| `/cid` | 无 | 获取当前会话完整 `Session ID` 及跨 Topic 读取示例 |
| `/title` | `<新标题>` | 修改当前 Topic 绑定的会话显示标题（不写入 `agy` 原始数据库） |
| `/last` / `/history` | 无 | 交互式推送当前会话最近 1～5 条问答（支持分页与导出 `.md`） |
| `/diff` | 无 | 查看当前绑定项目的 Git 变更摘要（支持分页与导出 `.md`） |
| `/send` | `[路径或关键字]` | 直接下载当前绑定项目目录内的文件（不经过 AI，严格防越权） |
| `/btw` | `<问题>` | 并发旁路提问，不影响主任务也不写入主会话历史 |
| `/compact` | 无 | 空闲时压缩当前会话上下文 |
| `/rewind` | 无 | 空闲时回退当前会话至上一轮 |
| `/model` | 无 | 打开模型、思考强度、执行模式与终端沙箱设置面板 |
| `/usage` | 无 | 查询实时配额、Credits 与上下文占比 |
| `/skills` / `/mcp` / `/agents` | 无 | 只读查看当前环境可用的 Skills、MCP 服务与自定义 Agents |
| `/whoami` | 无 | 查看当前 `user_id`、`chat_id` 与 `topic_id` |
| `/stop` | 无 | 立即中断当前任务并清空该 Topic 排队队列（收纳于高危菜单） |
| `/unbind` | 无 | 解除当前 Topic 的项目与会话绑定（收纳于高危菜单） |
| `/clear` | 无 | 清空本 Topic 历史聊天记录并保留绑定（收纳于高危菜单） |

---

## 开发与测试

```bash
cd /work/Projects/agy-telegram
python3 -B -m py_compile src/agy_telegram/*.py src/agy_telegram/*/*.py tests/*.py
python3 -B -m unittest discover -s tests -v
```

演进规划见 [ROADMAP.md](./ROADMAP.md)。
