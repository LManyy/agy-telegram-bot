# agy-telegram-bot 项目开发规范

- 对 `agy` 本地配置与会话数据库（`~/.gemini/`）仅限只读访问，禁止写入操作。
- 修改或新增 Bot 命令时，必须保持 `src/agy_telegram/bot.py` 命令路由、`src/agy_telegram/main.py` 中 `set_my_commands` 命令提示列表、`src/agy_telegram/ui/views.py` 中的 `help_text` 使用说明以及主菜单/子菜单按钮四处一致（纯参数输入型命令若无独立按钮，需在 `help_text` 中明确说明用法），并有单元测试校验一致性。
- 禁止将含真实 `botToken` 的 `config.json` 提交到 Git 仓库。
