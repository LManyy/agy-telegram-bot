"""基于 markdown-it-py 语法树的 Telegram HTML 渲染器。"""

from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import urlparse

from markdown_it import MarkdownIt
from markdown_it.token import Token

_MD = MarkdownIt("commonmark", {"html": False, "breaks": True, "linkify": False}).enable("table").enable("strikethrough")
# 允许语法树解析 file:// 等非 http 协议链接，再在渲染阶段统一转为 <code> 避免路径泄漏
_MD.validateLink = lambda _url: True  # type: ignore[method-assign]

_ALERT_ICONS: dict[str, str] = {
    "NOTE": "ℹ️ <b>Note</b>",
    "TIP": "💡 <b>Tip</b>",
    "IMPORTANT": "📌 <b>Important</b>",
    "WARNING": "⚠️ <b>Warning</b>",
    "CAUTION": "🚨 <b>Caution</b>",
}

_GREEK_MAP: dict[str, str] = {
    "alpha": "α", "beta": "β", "gamma": "γ", "Gamma": "Γ",
    "delta": "δ", "Delta": "Δ", "epsilon": "ε", "varepsilon": "ε",
    "zeta": "ζ", "eta": "η", "theta": "θ", "vartheta": "θ", "Theta": "Θ",
    "iota": "ι", "kappa": "κ", "lambda": "λ", "Lambda": "Λ",
    "mu": "µ", "nu": "ν", "xi": "ξ", "Xi": "Ξ",
    "pi": "π", "Pi": "Π", "rho": "ρ", "sigma": "σ", "Sigma": "Σ",
    "tau": "τ", "upsilon": "υ", "phi": "φ", "varphi": "φ", "Phi": "Φ",
    "chi": "χ", "psi": "ψ", "Psi": "Ψ", "omega": "ω", "Omega": "Ω",
}

_SYMBOL_MAP: dict[str, str] = {
    "rightarrow": "→", "to": "→", "longrightarrow": "⟶",
    "leftarrow": "←", "gets": "←", "longleftarrow": "⟵",
    "Rightarrow": "⇒", "Leftarrow": "⇐",
    "leftrightarrow": "↔", "Leftrightarrow": "⇔", "iff": "⇔",
    "uparrow": "↑", "downarrow": "↓", "mapsto": "↦",
    "approx": "≈", "sim": "∼", "simeq": "≃", "cong": "≅",
    "neq": "≠", "ne": "≠", "le": "≤", "leq": "≤", "ge": "≥", "geq": "≥",
    "ll": "≪", "gg": "≫", "pm": "±", "mp": "∓",
    "times": "×", "cdot": "·", "div": "÷", "circ": "°", "degree": "°",
    "infty": "∞", "in": "∈", "notin": "∉", "ni": "∋",
    "subset": "⊂", "supset": "⊃", "subseteq": "⊆", "supseteq": "⊇",
    "cup": "∪", "cap": "∩", "forall": "∀", "exists": "∃", "nexists": "∄",
    "nabla": "∇", "partial": "∂", "sum": "∑", "prod": "∏", "int": "∫",
    "ldots": "…", "cdots": "…", "dots": "…",
}

_SUP_MAP = str.maketrans("0123456789+-=()", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾")
_SUB_MAP = str.maketrans("0123456789+-=()", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎")

_ALERT_RE = re.compile(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$", re.IGNORECASE)
_CHECKBOX_RE = re.compile(r"^\[([ xX])\]\s+(.*)$")
_TAG_RE = re.compile(r"<[^>]+>")


def utf16_len(text: str) -> int:
    """返回字符串在 Telegram UTF-16 计数下的长度。"""
    if not text:
        return 0
    return len(text.encode("utf-16-le")) // 2


def truncate_utf16(text: str, max_units: int) -> str:
    """按 UTF-16 长度安全截断文本，不会截断代理对。"""
    if max_units <= 0 or not text:
        return ""
    if utf16_len(text) <= max_units:
        return text
    out: list[str] = []
    used = 0
    for ch in text:
        u = utf16_len(ch)
        if used + u > max_units:
            break
        out.append(ch)
        used += u
    return "".join(out)


def _clean_latex_inner(expr: str) -> str:
    res = expr.strip()
    res = re.sub(r"\\(?:text|mathrm|mathbf|mathit|mathsf|mathtt)\{([^{}]+)\}", r"\1", res)
    res = re.sub(r"\\frac\{([^{}]+)\}\{([^{}]+)\}", r"(\1)/(\2)", res)
    res = re.sub(r"\\sqrt\{([^{}]+)\}", r"√(\1)", res)
    res = re.sub(r"\^\{([0-9+-=()]+)\}", lambda m: m.group(1).translate(_SUP_MAP), res)
    res = re.sub(r"_\{([0-9+-=()]+)\}", lambda m: m.group(1).translate(_SUB_MAP), res)
    res = re.sub(r"\^([0-9+-])", lambda m: m.group(1).translate(_SUP_MAP), res)
    res = re.sub(r"_([0-9+-])", lambda m: m.group(1).translate(_SUB_MAP), res)
    res = re.sub(
        r"\\([a-zA-Z]+)",
        lambda m: _SYMBOL_MAP.get(m.group(1)) or _GREEK_MAP.get(m.group(1)) or m.group(1),
        res,
    )
    return re.sub(r"\s{2,}", " ", res).strip()


def sanitize_latex(text: str) -> str:
    """将常见 LaTeX 数学表达式与符号转为可读 Unicode 文本。"""
    if "$" not in text and "\\" not in text:
        return text
    res = re.sub(r"\$\$([\s\S]+?)\$\$", lambda m: _clean_latex_inner(m.group(1)), text)
    res = re.sub(r"\\\[([\s\S]+?)\\\]", lambda m: _clean_latex_inner(m.group(1)), res)
    res = re.sub(r"\\\(([\s\S]+?)\\\)", lambda m: _clean_latex_inner(m.group(1)), res)
    res = re.sub(
        r"\$([^$\n]+?)\$",
        lambda m: _clean_latex_inner(m.group(1))
        if re.search(r"\\[a-zA-Z]|[\^_{}=<>±×÷]|^[a-zA-Z]$", m.group(1).strip())
        else m.group(0),
        res,
    )
    res = re.sub(
        r"\\([a-zA-Z]+)",
        lambda m: _SYMBOL_MAP.get(m.group(1)) or _GREEK_MAP.get(m.group(1)) or m.group(0),
        res,
    )
    return res


def _is_supported_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme in {"http", "https"} and bool(parsed.netloc):
        return True
    return parsed.scheme == "tg" and (bool(parsed.netloc) or bool(parsed.path))


def _strip_tags_unescape(html_fragment: str) -> str:
    return html.unescape(_TAG_RE.sub("", html_fragment))


def _render_inline(tokens: list[Token] | None) -> str:
    """将 inline token 序列渲染为合法嵌套的 Telegram HTML。"""
    if not tokens:
        return ""
    out: list[str] = []
    # 栈记录打开的标签名；特殊值 "__LOCAL_LINK__" 表示本地路径链接（跳过 <a> 包裹）
    stack: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        t = tok.type
        if t == "text":
            out.append(html.escape(sanitize_latex(tok.content), quote=False))
        elif t == "softbreak" or t == "hardbreak":
            out.append("\n")
        elif t == "code_inline":
            if stack and stack[-1] == "__LOCAL_LINK__":
                # 已在外层按本地路径处理，直接包 <code> 即可
                out.append(f"<code>{html.escape(tok.content, quote=False)}</code>")
            else:
                out.append(f"<code>{html.escape(tok.content, quote=False)}</code>")
        elif t == "strong_open":
            out.append("<b>")
            stack.append("b")
        elif t == "strong_close":
            if "b" in stack:
                stack.remove("b")
                out.append("</b>")
        elif t == "em_open":
            out.append("<i>")
            stack.append("i")
        elif t == "em_close":
            if "i" in stack:
                stack.remove("i")
                out.append("</i>")
        elif t == "s_open":
            out.append("<s>")
            stack.append("s")
        elif t == "s_close":
            if "s" in stack:
                stack.remove("s")
                out.append("</s>")
        elif t == "link_open":
            href = str(tok.attrGet("href") or "")
            if _is_supported_url(href):
                out.append(f'<a href="{html.escape(href, quote=True)}">')
                stack.append("a")
            else:
                # 收集到对应 link_close，避免 file:// / conversation:// 路径泄漏或触发 .py 误判域名
                buf: list[Token] = []
                depth = 1
                j = i + 1
                while j < len(tokens) and depth > 0:
                    if tokens[j].type == "link_open":
                        depth += 1
                    elif tokens[j].type == "link_close":
                        depth -= 1
                        if depth == 0:
                            break
                    buf.append(tokens[j])
                    j += 1
                inner_plain = _strip_tags_unescape(_render_inline(buf)).strip()
                if inner_plain:
                    out.append(f"<code>{html.escape(inner_plain, quote=False)}</code>")
                i = j
        elif t == "link_close":
            if "a" in stack:
                stack.remove("a")
                out.append("</a>")
        elif t == "image":
            src = str(tok.attrGet("src") or "")
            alt = tok.content or _strip_tags_unescape(_render_inline(tok.children))
            alt = alt.strip()
            if _is_supported_url(src):
                label = html.escape(alt or "Image", quote=False)
                out.append(f'🖼 <a href="{html.escape(src, quote=True)}">{label}</a>')
            elif alt:
                out.append(f"🖼 <i>{html.escape(alt, quote=False)}</i>")
        elif t == "html_inline":
            out.append(html.escape(tok.content, quote=False))
        i += 1

    while stack:
        tag = stack.pop()
        if not tag.startswith("__"):
            out.append(f"</{tag}>")
    return "".join(out)


def _find_matching_close(tokens: list[Token], start: int, open_type: str, close_type: str) -> int:
    depth = 0
    for idx in range(start, len(tokens)):
        if tokens[idx].type == open_type:
            depth += 1
        elif tokens[idx].type == close_type:
            depth -= 1
            if depth == 0:
                return idx
    return len(tokens) - 1


def _render_table(tokens: list[Token], start: int, end: int) -> str:
    """将 Markdown 表格转为手机窄屏友好的卡片列表。"""
    headers: list[str] = []
    rows: list[list[str]] = []
    in_head = False
    cur_row: list[str] = []
    i = start + 1
    while i < end:
        tok = tokens[i]
        if tok.type == "thead_open":
            in_head = True
        elif tok.type == "thead_close":
            in_head = False
        elif tok.type == "tr_open":
            cur_row = []
        elif tok.type == "tr_close":
            if in_head:
                headers = cur_row
            else:
                rows.append(cur_row)
        elif tok.type in ("th_open", "td_open"):
            cell_html = ""
            if i + 1 < end and tokens[i + 1].type == "inline":
                cell_html = _render_inline(tokens[i + 1].children).strip()
            cur_row.append(cell_html)
        i += 1

    if not rows:
        if headers:
            return " · ".join(f"<b>{html.escape(_strip_tags_unescape(h), quote=False)}</b>" for h in headers if h)
        return ""

    col_count = max(len(headers), *(len(r) for r in rows))
    cards: list[str] = []
    for r_idx, row in enumerate(rows, start=1):
        padded = row + [""] * (col_count - len(row))
        if all(not _strip_tags_unescape(c).strip() for c in padded):
            continue
        if col_count == 2:
            key = html.escape(_strip_tags_unescape(padded[0]).strip(), quote=False)
            val = padded[1] or "—"
            cards.append(f"• <b>{key}:</b> {val}")
        else:
            title_raw = _strip_tags_unescape(padded[0]).strip()
            if not title_raw:
                h0 = _strip_tags_unescape(headers[0]).strip() if headers else ""
                title_raw = f"{h0} {r_idx}" if h0 else f"Item {r_idx}"
            lines = [f"🔹 <b>{html.escape(title_raw, quote=False)}</b>"]
            for c in range(1, col_count):
                h_raw = _strip_tags_unescape(headers[c]).strip() if c < len(headers) else f"Field {c + 1}"
                val = padded[c] or "—"
                lines.append(f"  ▫️ <i>{html.escape(h_raw or f'Field {c + 1}', quote=False)}:</i> {val}")
            cards.append("\n".join(lines))
    return "\n\n".join(cards)


def _render_list(tokens: list[Token], start: int, end: int, depth: int = 0) -> list[str]:
    """递归渲染有序/无序列表（含嵌套列表与任务复选框）。"""
    ordered = tokens[start].type == "ordered_list_open"
    counter = int(tokens[start].attrGet("start") or 1) if ordered else 1
    lines: list[str] = []
    i = start + 1
    while i < end:
        if tokens[i].type == "list_item_open":
            item_end = _find_matching_close(tokens, i, "list_item_open", "list_item_close")
            bullet = _list_marker(ordered, counter, depth)
            if ordered:
                counter += 1
            first_para_done = False
            j = i + 1
            while j < item_end:
                sub = tokens[j]
                if sub.type == "paragraph_open":
                    p_end = _find_matching_close(tokens, j, "paragraph_open", "paragraph_close")
                    inline_tok = tokens[j + 1] if (j + 1 < p_end and tokens[j + 1].type == "inline") else None
                    rendered = _render_inline(inline_tok.children if inline_tok else None)
                    if not first_para_done:
                        first_para_done = True
                        m = _CHECKBOX_RE.match(rendered)
                        if m:
                            icon = "✅" if m.group(1).strip() else "⬜"
                            indent = "  " * min(depth, 3)
                            lines.append(f"{indent}{icon} {m.group(2)}")
                        else:
                            lines.append(f"{bullet}{rendered}")
                    else:
                        indent = "  " * (depth + 1)
                        lines.append(f"{indent}{rendered}")
                    j = p_end + 1
                    continue
                if sub.type in ("bullet_list_open", "ordered_list_open"):
                    sub_close = "bullet_list_close" if sub.type == "bullet_list_open" else "ordered_list_close"
                    sub_end = _find_matching_close(tokens, j, sub.type, sub_close)
                    lines.extend(_render_list(tokens, j, sub_end, depth + 1))
                    j = sub_end + 1
                    continue
                if sub.type == "fence":
                    lines.append(_render_fence(sub))
                j += 1
            i = item_end + 1
            continue
        i += 1
    return lines


def _list_marker(ordered: bool, index: int, depth: int) -> str:
    indent = "  " * min(depth, 4)
    if ordered:
        return f"{indent}{index}. "
    if depth == 0:
        return "• "
    if depth == 1:
        return "  ▫️ "
    return f"{indent}– "


def _render_fence(tok: Token) -> str:
    lang = (tok.info or "").strip().split()[0] if (tok.info or "").strip() else ""
    code = html.escape(tok.content.rstrip("\n"), quote=False)
    if lang:
        return f'<pre><code class="language-{html.escape(lang, quote=True)}">{code}</code></pre>'
    return f"<pre><code>{code}</code></pre>"


def _render_blockquote(tokens: list[Token], start: int, end: int) -> str:
    """渲染引用块，支持 GitHub Alerts 与超长自动折叠。"""
    inner_blocks = _render_block_range(tokens, start + 1, end)
    body = "\n".join(b for b in inner_blocks if b)
    if not body:
        return ""
    lines = body.split("\n")
    first_plain = _strip_tags_unescape(lines[0]).strip()
    m = _ALERT_RE.match(first_plain)
    if m:
        kind = m.group(1).upper()
        header = _ALERT_ICONS.get(kind, f"📌 <b>{html.escape(kind, quote=False)}</b>")
        # 若原首行带后续文本，从原始 html 行剥离 [!KIND] 前缀
        rest_html = re.sub(r"^\s*\[![a-zA-Z]+\]\s*", "", lines[0], count=1).strip()
        new_lines = [header]
        if rest_html:
            new_lines.append(rest_html)
        new_lines.extend(lines[1:])
        body = "\n".join(new_lines)

    plain_len = len(_strip_tags_unescape(body))
    expandable = plain_len > 600 or body.count("\n") >= 8
    open_tag = "<blockquote expandable>" if expandable else "<blockquote>"
    return f"{open_tag}{body}</blockquote>"


def _render_block_range(tokens: list[Token], start: int, end: int) -> list[str]:
    """将指定区间内的块级 Token 列表渲染为独立的 Telegram HTML 块列表。"""
    blocks: list[str] = []
    i = start
    while i < end:
        tok = tokens[i]
        t = tok.type
        if t == "heading_open":
            close_i = _find_matching_close(tokens, i, "heading_open", "heading_close")
            inline_tok = tokens[i + 1] if (i + 1 < close_i and tokens[i + 1].type == "inline") else None
            rendered = _render_inline(inline_tok.children if inline_tok else None)
            if rendered:
                blocks.append(f"<b>{rendered}</b>")
            i = close_i + 1
        elif t == "paragraph_open":
            close_i = _find_matching_close(tokens, i, "paragraph_open", "paragraph_close")
            inline_tok = tokens[i + 1] if (i + 1 < close_i and tokens[i + 1].type == "inline") else None
            rendered = _render_inline(inline_tok.children if inline_tok else None)
            if rendered:
                blocks.append(rendered)
            i = close_i + 1
        elif t == "fence":
            blocks.append(_render_fence(tok))
            i += 1
        elif t == "code_block":
            # 4 空格缩进段落：在 LLM 回复中多为续行文本，避免误渲染成代码块
            text = html.escape(sanitize_latex(tok.content.rstrip("\n")), quote=False)
            if text:
                blocks.append(text)
            i += 1
        elif t == "blockquote_open":
            close_i = _find_matching_close(tokens, i, "blockquote_open", "blockquote_close")
            q_html = _render_blockquote(tokens, i, close_i)
            if q_html:
                blocks.append(q_html)
            i = close_i + 1
        elif t in ("bullet_list_open", "ordered_list_open"):
            close_type = "bullet_list_close" if t == "bullet_list_open" else "ordered_list_close"
            close_i = _find_matching_close(tokens, i, t, close_type)
            list_lines = _render_list(tokens, i, close_i, depth=0)
            if list_lines:
                blocks.append("\n".join(list_lines))
            i = close_i + 1
        elif t == "table_open":
            close_i = _find_matching_close(tokens, i, "table_open", "table_close")
            tbl = _render_table(tokens, i, close_i)
            if tbl:
                blocks.append(tbl)
            i = close_i + 1
        elif t == "hr":
            blocks.append("───────────────")
            i += 1
        elif t == "html_block":
            raw = tok.content.strip()
            if raw:
                blocks.append(html.escape(raw, quote=False))
            i += 1
        else:
            i += 1
    return blocks


def markdown_to_tg_html(text: str) -> str:
    """将常见 Markdown 转换为安全的 Telegram HTML。"""
    if not text:
        return ""
    tokens = _MD.parse(text)
    blocks = _render_block_range(tokens, 0, len(tokens))
    return "\n\n".join(b for b in blocks if b)
