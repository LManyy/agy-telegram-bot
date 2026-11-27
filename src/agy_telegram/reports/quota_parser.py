"""配额、Credits 与上下文的纯函数解析和渲染。"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class QuotaLimit:
    value: str | None = None
    refresh: str | None = None


@dataclass(frozen=True)
class QuotaSection:
    weekly: QuotaLimit = field(default_factory=QuotaLimit)
    five_hour: QuotaLimit = field(default_factory=QuotaLimit)


@dataclass(frozen=True)
class QuotaReport:
    account: str | None = None
    gemini: QuotaSection = field(default_factory=QuotaSection)
    claude: QuotaSection = field(default_factory=QuotaSection)
    general: QuotaSection = field(default_factory=QuotaSection)
    argon: QuotaSection = field(default_factory=QuotaSection)


@dataclass(frozen=True)
class ContextMetrics:
    model: str | None = None
    used_tokens: int | None = None
    limit_tokens: int | None = None
    pct: float | None = None
    usage_line: str | None = None
    categories: tuple[str, ...] = ()
    free_line: str | None = None
    checkpoint_line: str | None = None
    checkpoint_detail: str | None = None
    artifacts_count: int = 0


@dataclass(frozen=True)
class CreditsReport:
    """余额、充值链接和无法结构化的报告正文。"""

    credits_remaining: str | None = None
    purchase_url: str | None = None
    fallback_lines: tuple[str, ...] = ()


def clean_ansi(text: str) -> str:
    """清理 ANSI、OSC 和终端控制字符。"""
    text = re.sub(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)', '', text)
    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', text)
    text = re.sub(r'\x1b[()#%*+\-.][0-9a-zA-Z]', '', text)
    text = re.sub(r'\x1b[@-Z\\-_]', '', text)
    return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', text).replace('\r', '')


def _plain(text: str) -> str:
    """转义 Markdown 正文中的格式字符。"""
    return re.sub(r'([\\`*_\[\]])', r'\\\1', text)


def _panel(raw: str, title: str) -> str:
    text = clean_ansi(raw).strip()
    matches = list(re.finditer(title, text, re.I))
    return text[matches[-1].start():] if matches else text


def _duration(text: str | None) -> float | None:
    units = {'d': 1440, 'h': 60, 'm': 1, 's': 1 / 60}
    parts = re.findall(r'(\d+(?:\.\d+)?)\s*(days?|hours?|hrs?|minutes?|mins?|seconds?|secs?|[dhms])\b', text or '', re.I)
    return sum(float(n) * units[u[0].lower()] for n, u in parts) if parts else None


def _limits(text: str) -> QuotaSection:
    limits: dict[str, QuotaLimit] = {}
    pattern = r'(Weekly|(?:Five|5)[ -]*Hour)\s*(?:Limit|Usage)?(?:\s*Remaining)?'
    matches = list(re.finditer(pattern, text, re.I))
    for index, match in enumerate(matches):
        key = 'weekly' if match[1].lower() == 'weekly' else 'five_hour'
        if key in limits:
            continue
        block = text[match.end():matches[index + 1].start() if index + 1 < len(matches) else len(text)]
        value = re.search(r'Disabled|\d+(?:\.\d+)?\s*%|Quota available', block, re.I)
        refresh = re.search(r'Refreshes\s*in\s*((?:\d+(?:\.\d+)?\s*(?:days?|hours?|hrs?|minutes?|mins?|seconds?|secs?|[dhms])\b\s*)+)', block, re.I)
        limits[key] = QuotaLimit(value[0].strip() if value else None, refresh[1].strip() if refresh else None)
    return QuotaSection(**limits)


def parse_usage_quota(raw_text: str) -> QuotaReport:
    """提取最后一份配额面板，避免自动补全列表与底部状态栏干扰。"""
    panel = _panel(raw_text, r'Models\s*&\s*Quota')
    if not re.search(r'Models\s*&\s*Quota|Weekly|(?:Five|5)[ -]*Hour|Quota available', panel, re.I):
        raise ValueError('AGY 未返回 Models & Quota 报告')
    # 截断面板尾部说明及 CLI 底部 statusline，防止其中的 "weekly 43% left" 污染分组额度
    panel = re.split(r'(?:│\s*)?Within each group\b', panel, maxsplit=1, flags=re.I)[0]
    # 剔除组内模型列表行，避免其中列出的模型名被误匹配为独立分组标题
    panel = re.sub(r'(?im)^.*Models within this group:.*$', '', panel)
    email = re.search(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b', panel)
    account = re.search(r'(?:Account|User|Email|Signed in as|Logged in as)[:\s]+([^\n│]+)', panel, re.I)
    # TUI 刷新时组标题可能紧跟在前一行路径末尾（如 /tmpGEMINI MODELS）
    headers = list(
        re.finditer(
            r'(?i)(Gemini\s*Models?|Claude\s*(?:(?:and|&|/)\s*GPT(?:\s*Models?)?|Models?)|Gemini\s*4\s*Argon)\b',
            panel,
        )
    )
    sections: dict[str, QuotaSection] = {}
    for index, header in enumerate(headers):
        key = 'argon' if 'argon' in header[1].lower() else 'claude' if header[1].lower().startswith('claude') else 'gemini'
        if key in sections:
            continue
        sections[key] = _limits(panel[header.end():headers[index + 1].start() if index + 1 < len(headers) else len(panel)])
    has_limits = any(s.weekly.value or s.five_hour.value for s in sections.values())
    return QuotaReport(account=email[0] if email else account[1].strip() if account else None,
                       general=QuotaSection() if has_limits else _limits(panel), **sections)


def _bar(pct: float) -> str:
    filled = math.floor(max(0, min(100, pct)) / 10 + 0.5)
    return '█' * filled + '░' * (10 - filled)


def _limit_line(label: str, limit: QuotaLimit, window: int) -> str | None:
    if not limit.value:
        return None
    refresh = f' (in {_plain(limit.refresh)})' if limit.refresh else ''
    if 'disabled' in limit.value.lower():
        return f'• {label}: ⚪ Disabled{refresh}'
    match = re.search(r'(\d+(?:\.\d+)?)\s*%', limit.value)
    if not match:
        return f'• {label}: {_plain(limit.value)}{refresh}'
    pct = float(match[1])
    remaining = _duration(limit.refresh)
    indicator = '🔴' if pct < 10 else '🟡' if pct < 30 else '🟢'
    pace = ''
    if remaining is not None:
        delta = pct - max(0, min(1, remaining / window)) * 100
        indicator = '🔴' if pct < 10 or delta < -12 else '🟡' if delta < -3 else '⭐' if delta >= 10 else '🟢'
        tag = 'On track' if indicator == '🟢' and -2 <= delta <= .5 else f'{math.floor(delta + .5):+d}%'
        pace = f' · Pace: {indicator} {tag}'
    return f'• {label}: {indicator} **{match[1]}%** `{_bar(pct)}`{refresh}{pace}'


def render_usage_report(report: QuotaReport) -> str:
    """渲染配额、进度条和按重置时间计算的 Pace。"""
    lines = ['📊 **Models & Quota**']
    if report.account:
        lines.append(f'Account: {_plain(report.account)}')
    for name, section in [('Gemini Models', report.gemini), ('Claude & GPT Models', report.claude), ('Gemini 4 Argon', report.argon), ('Antigravity Quota', report.general)]:
        values = [_limit_line('Weekly', section.weekly, 10080), _limit_line('5-Hour', section.five_hour, 300)]
        if any(values):
            lines.extend(['', f'**{name}**', *(v for v in values if v)])
    return '\n'.join(lines)


def parse_credits(raw_text: str) -> CreditsReport:
    """提取 Credits 余额及充值地址。"""
    text = _panel(raw_text, r'(?:AGY|G1) Credits\s*\n')
    if not re.search(r'credits?|balance|purchase|buy', text, re.I):
        raise ValueError('AGY 未返回 Credits 报告')
    credits = re.search(r'(?:(?:G1\s+)?credits\s*remaining|(?:available\s+)?credits|balance)[:\s]*([0-9$][^\n\r│]*)', text, re.I) or re.search(r'(\d+(?:\.\d+)?\s*(?:G1\s+)?credits)', text, re.I)
    url = re.search(r'https?://[^\s)│<>]+', text)
    fallback = tuple(line.strip() for line in text.splitlines() if line.strip() and '/credits' not in line and not line.lstrip().startswith(('❯', '>')))
    return CreditsReport(credits[1].strip() if credits else None, url[0] if url else None, fallback if not credits and not url else ())


def render_credits_report(report: CreditsReport) -> str:
    """渲染余额和充值链接。"""
    lines = ['💳 **AGY Credits**']
    if report.credits_remaining:
        lines.append(f'• Credits Remaining: **{_plain(report.credits_remaining)}**')
    if report.purchase_url:
        lines.append(f'• Purchase / Top-up: {_plain(report.purchase_url)}')
    if not report.credits_remaining and not report.purchase_url:
        lines.extend(_plain(line) for line in report.fallback_lines)
    return '\n'.join(lines)


def _tokens(value: str) -> int:
    value = value.replace(',', '').lower()
    return round(float(value.rstrip('km')) * (1000 if value.endswith('k') else 1000000 if value.endswith('m') else 1))


def parse_context(raw_text: str) -> ContextMetrics:
    """提取上下文总量、分类及检查点。"""
    text = _panel(raw_text, r'Context Usage|Active Context')
    if not re.search(r'Context Usage|Active Context|Context window|Estimated tokens', text, re.I):
        raise ValueError('AGY 未返回 Active Context 报告')
    text = re.split(r'\n\s*(?:Related:|esc to cancel)', text, flags=re.I)[0]
    lines = [re.sub(r'^[□◉⛁⊠\s│]+', '', line).strip() for line in text.splitlines()]
    pair = re.search(r'([\d.,]+[kKmM]?)\s*/\s*([\d.,]+[kKmM]?)\s*tokens', text, re.I)
    used, total = (_tokens(pair[1]), _tokens(pair[2])) if pair else (None, None)
    percentage = re.search(r'tokens[^\n]*\(\s*([\d.]+)%\s*\)|tokens[^\n]*\n\s*[□◉⛁⊠\s│]*\(\s*([\d.]+)%\s*\)', text, re.I)
    pct = float(percentage[1] or percentage[2]) if percentage else used / total * 100 if total and used is not None else None
    def first(pattern: str) -> str | None:
        return next((line for line in lines if re.search(pattern, line, re.I)), None)
    model = next((line[:line.find('·')].strip() for line in lines if pair and pair[0] in line), None)
    return ContextMetrics(model, used, total, max(0, min(100, pct)) if pct is not None else None,
                          first(r'^estimated usage'), tuple(line for line in lines if re.match(r'(?:User messages|Agent responses|Tool calls|System prompt|System tools|Skills|Subagents):', line, re.I)),
                          first(r'^free space:'), first(r'^checkpoints?'), first(r'^└?\s*checkpoint \d+'),
                          sum(bool(re.match(r'└ .*\.\w+:\s*[\d.]+k? tokens$', line, re.I)) for line in lines))


def render_context_report(report: ContextMetrics) -> str:
    """渲染上下文用量、分类及进度条。"""
    lines = ['🧠 **Active Context**']
    if report.model:
        lines.append(_plain(report.model))
    if report.used_tokens is not None:
        lines.append(f'{report.used_tokens:,}/{report.limit_tokens or 0:,} tokens')
    if report.pct is not None:
        indicator = '🔴' if report.pct >= 90 else '🟡' if report.pct >= 70 else '🟢'
        lines.append(f'{indicator} {report.pct:g}% `{_bar(report.pct)}`')
    lines.extend(_plain(line) for line in (report.usage_line, *report.categories, report.free_line, report.checkpoint_line, report.checkpoint_detail) if line)
    if report.artifacts_count:
        lines.append(f'Artifacts: {report.artifacts_count}')
    return '\n'.join(lines)
