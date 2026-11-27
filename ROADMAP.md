# agy-telegram 演进路线图与参考特性清单

本项目以 Python 实现，作为 `/work/Projects/agy-cli/` 下的独立子项目演进，核心思路与特性分别借鉴自社区项目及本仓库实践：

## 参考来源对照
| 特性 | 参考来源 | 说明 |
| :--- | :--- | :--- |
| Forum Topic 1:1 绑定项目/目录 | `ccgram` / `takopi` / `acpgram` | 1 个群组 Topic 对应 1 个项目根目录与会话，防止跨项目串台 |
| 只读查库分页 `/resume` | `antigravity-cli-telegram-bot` / `agy_store.py` | 只读查询 `conversation_summaries.db` 与 `projects/*.json` |
| 单会话队列锁 (`isDraining`) & `/stop` | `antigravity-cli-telegram-bot` | 防止同一 Topic 并发消息撞车，支持随时终止执行 |
| 流式 `editMessage` 节流 & 4096 字符分包 | `antigravity-cli-telegram-bot` / `takopi` | 每 ~1.2s 合并刷新，超长按段落与代码块边界安全分包 |
| 手机端 Inline 权限审批按钮 | `acpgram` / `ccgram` | 基于 `agy acp` 捕获工具确认请求，推送 `[允许] [拒绝]` 按钮 |
| 图片/文档收发（`uploads/`） | `antigravity-cli-telegram-bot` | 附件落地到项目工作区并传给 `agy` |
| 末尾精简状态行 | `agy-cli-telegram` / `statusline.sh` | 回复末尾附带项目名、分支、模式及配额摘要 |
| `Projects` 强约束 & 不落地 `CLI Project` | 本仓库 `agy_helper.py` / `agy_project_guard.py` | 未绑定或非根目录禁止启动会话 |
| `systemd --user` 守护保活 | `agy-to-im` | 后台常驻运行，仅通过长轮询连接 Telegram |

---

## 分阶段实施计划

### Phase 1：最小 Bot 接入（当前阶段）
- [x] 子项目骨架（`pyproject.toml`、`src/agy_telegram/`、`tests/`）
- [x] 配置加载与 `allowUserIds` / `allowedChatIds` 严格白名单鉴权
- [x] 基于 `httpx` 的 Telegram Long Polling (`getUpdates`)
- [x] 基础命令与接入验证：`/start`、`/ping`、`/whoami`（输出 `user_id`、`chat_id`、`topic_id`）
- [x] 仅只读接入本地项目数据：`/proj [关键字]`、`/bind <项目名或路径>`、`/unbind`、`/status`

### Phase 2：`--project` + `stream-json` / `agy acp` 对话闭环与交互升级（已完成）
- [x] 切换底层支持 `agy acp` 实时交互与 `agy -p --project <id> --output-format stream-json`，确保会话严格归属目标项目
- [x] Topic 内强制“先绑定项目 + 先选会话”，失效会话主动巡检提醒并拒绝静默新建
- [x] `/new <会话名>` 创建命名会话、`/resume` 分页按钮选择、`/stop` 中断进程组、`/clear` 清理本 Topic 历史消息
- [x] 紧凑单入口 `📋 主菜单` + 多级 Inline 控制面板、`commandOnlyChatIds` 仅命令群组限制与 `setMyCommands` 自动注册
- [x] 流式 `editMessageText` 节流刷新 + 思考 10 秒心跳 + 4096 字符代码块安全分包与 Markdown→HTML 渲染
- [x] 按群组/Topic 定时自动删除与命令交互删除（警告/提醒/停止回执保留）、滚动文件日志与单实例防重锁（`--replace`）

### Phase 3：交互审批与会话恢复（已完成）
- [x] 工具权限确认（`ask`）转为 Telegram Inline 三按钮（允许 / 🔓 本会话自动通过 / 拒绝），项目内文件读写自动放行
- [x] `/resume` 只读查询该项目历史会话并分页按钮恢复，`/last`（`/history`）支持 1~5 条历史问答按序推送
- [x] `/model`、`/usage` 快捷查看入口（在无本地数据时诚实提示限制）

### Phase 4：多媒体与守护部署集成（已完成）
- [x] Telegram 图片与文档附件（`photo` / `document`，<=20MB）下载至工作区 `.agy-telegram-uploads/` 并传入 `agy`
- [x] `systemd --user` 服务模板（`telegram-bot/deploy/agy-telegram.service`）
- [x] 在主项目 `install.sh` 中增加 `--with-telegram` 可选关联部署入口

### Phase 5：渲染引擎与超长消息翻页升级
- [x] 引入 `markdown-it-py` Token 树解析与 Telegram 白名单 HTML 渲染器，支持表格卡片、嵌套样式、UTF-16 预算分包及流式中间帧实时渲染（借鉴 `.refs/takopi` 与 `.refs/antigravity-cli-telegram-bot`）
- [x] 超长回复改为单条消息内联翻页（`⬅ 上一页 · 1/N · 下一页 ➡` + 持久化 `~/.config/agy-telegram/pages_cache.json` + 一键导出 `.md`），避免多条气泡刷屏
- [x] 内置命令与交互增强（`/skills` / `/mcp` / `/agents` 只读环境面板、发图直传 ACP 原生 `image` 块、`agent_thought_chunk` 思考流摘要、`sandbox` 热切换、忙碌时中断/排队选择、`/title` / `/compact` / `/rewind`）

### Phase 6：进阶会话控制（待讨论）
- [ ] `/fork`（`/branch`）：克隆当前会话到新分支继续探索（需确认与本地 `agy` 会话存储/ACP 的交互方式）
