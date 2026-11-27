from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agy_telegram.formatter import markdown_to_tg_html, split_markdown_chunks  # noqa: E402
from agy_telegram.md_renderer import truncate_utf16, utf16_len  # noqa: E402


class MarkdownRendererTests(unittest.TestCase):
    def test_nested_inline_and_code_in_bold(self) -> None:
        raw = "这是 **包含 `formatter.py` 的加粗** 和 __双下划线__ 以及 _斜体_ 和 ~~删除~~"
        html = markdown_to_tg_html(raw)
        self.assertIn("<b>包含 <code>formatter.py</code> 的加粗</b>", html)
        self.assertIn("<b>双下划线</b>", html)
        self.assertIn("<i>斜体</i>", html)
        self.assertIn("<s>删除</s>", html)

    def test_local_file_and_conversation_links_sanitized(self) -> None:
        raw = "查看 [formatter.py](file:///work/Projects/agy-cli/formatter.py) 与 [会话](conversation://abc-123)"
        html = markdown_to_tg_html(raw)
        self.assertNotIn("file://", html)
        self.assertNotIn("conversation://", html)
        self.assertIn("<code>formatter.py</code>", html)
        self.assertIn("<code>会话</code>", html)

    def test_images_and_divider(self) -> None:
        raw = "![架构图](https://example.com/a.png)\n\n![截图](/tmp/a.png)\n\n---"
        html = markdown_to_tg_html(raw)
        self.assertIn('🖼 <a href="https://example.com/a.png">架构图</a>', html)
        self.assertIn("🖼 <i>截图</i>", html)
        self.assertIn("───────────────", html)

    def test_tables_converted_to_mobile_cards(self) -> None:
        two_col = "| 项目 | 状态 |\n| --- | --- |\n| 渲染 | **完成** |"
        html2 = markdown_to_tg_html(two_col)
        self.assertIn("• <b>渲染:</b> <b>完成</b>", html2)

        multi_col = (
            "| 模块 | 方案 | 风险 |\n"
            "| --- | --- | --- |\n"
            "| formatter | `markdown-it-py` | 低 |\n"
        )
        html3 = markdown_to_tg_html(multi_col)
        self.assertIn("🔹 <b>formatter</b>", html3)
        self.assertIn("▫️ <i>方案:</i> <code>markdown-it-py</code>", html3)
        self.assertIn("▫️ <i>风险:</i> 低", html3)

    def test_nested_lists_ordered_and_checkboxes(self) -> None:
        raw = (
            "- [x] 已完成\n"
            "- [ ] 待办\n"
            "1. 第一步\n"
            "   - 子项 A\n"
            "     - 子项 B\n"
            "2. 第二步\n"
        )
        html = markdown_to_tg_html(raw)
        self.assertIn("✅ 已完成", html)
        self.assertIn("⬜ 待办", html)
        self.assertIn("1. 第一步", html)
        self.assertIn("  ▫️ 子项 A", html)
        self.assertIn("    – 子项 B", html)
        self.assertIn("2. 第二步", html)

    def test_alerts_and_expandable_blockquote(self) -> None:
        alert = "> [!WARNING] 注意事项\n> 第一行内容"
        html_alert = markdown_to_tg_html(alert)
        self.assertIn("<blockquote>⚠️ <b>Warning</b>\n注意事项\n第一行内容</blockquote>", html_alert)

        long_quote = "\n".join(f"> 第 {i} 行详细日志输出内容" for i in range(12))
        html_exp = markdown_to_tg_html(long_quote)
        self.assertTrue(html_exp.startswith("<blockquote expandable>"))
        self.assertTrue(html_exp.endswith("</blockquote>"))

    def test_streaming_unclosed_fence_and_indented_text(self) -> None:
        streaming = "    这是四空格缩进续行\n\n```python\nprint('hello')"
        html = markdown_to_tg_html(streaming)
        self.assertNotIn("<pre><code>这是四空格缩进续行", html)
        self.assertIn('<pre><code class="language-python">print(\'hello\')</code></pre>', html)

    def test_latex_symbols_and_math(self) -> None:
        raw = r"满足 $x^2 + \alpha \le \beta$ 且 $\text{a} \rightarrow \text{b}$"
        html = markdown_to_tg_html(raw)
        self.assertIn("x² + α ≤ β", html)
        self.assertIn("a → b", html)

    def test_utf16_expansion_safe_split(self) -> None:
        # 密集 '<' 会使 HTML 膨胀为 '&lt;'（4 倍长度）
        dense = ("<" * 150 + "\n") * 20
        chunks = split_markdown_chunks(dense, limit=3400)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(utf16_len(markdown_to_tg_html(chunk)), 4000)

        # emoji 占 2 个 UTF-16 code units，不应被截断损坏
        emojis = "🚀" * 10
        self.assertEqual(utf16_len(emojis), 20)
        self.assertEqual(truncate_utf16(emojis, 5), "🚀🚀")


if __name__ == "__main__":
    unittest.main()
