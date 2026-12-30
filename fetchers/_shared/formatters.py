"""新经销生意参谋 — 输出格式化工具"""

from typing import Any


def fmt_money(val: Any, prefix: str = "¥") -> str:
    """格式化金额：¥1,234,567.89"""
    try:
        v = float(val)
    except (ValueError, TypeError):
        return f"{prefix}0.00"
    if abs(v) >= 10000:
        return f"{prefix}{v:,.0f}"
    return f"{prefix}{v:,.2f}"


def fmt_pct(val: Any, decimal: int = 1) -> str:
    """格式化百分比：20.5%"""
    try:
        v = float(val)
    except (ValueError, TypeError):
        return "0.0%"
    return f"{v:.{decimal}f}%"


def fmt_number(val: Any, decimal: int = 0) -> str:
    """格式化数字：1,234"""
    try:
        v = float(val)
    except (ValueError, TypeError):
        return "0"
    if decimal == 0:
        return f"{v:,.0f}"
    return f"{v:,.{decimal}f}"


def fmt_days(val: Any) -> str:
    """格式化天数"""
    try:
        v = float(val)
    except (ValueError, TypeError):
        return "0天"
    return f"{v:.0f}天"


def trend_arrow(current: Any, previous: Any) -> str:
    """趋势箭头"""
    try:
        c, p = float(current), float(previous)
    except (ValueError, TypeError):
        return "→"
    if c > p * 1.01:
        return "↑"
    elif c < p * 0.99:
        return "↓"
    return "→"


def trend_emoji(current: Any, previous: Any, higher_is_better: bool = True) -> str:
    """趋势表情：涨了好/坏"""
    try:
        c, p = float(current), float(previous)
    except (ValueError, TypeError):
        return ""
    if c > p * 1.01:
        return "📈" if higher_is_better else "📉"
    elif c < p * 0.99:
        return "📉" if higher_is_better else "📈"
    return "➡️"


def make_table(
    headers: list[Any], rows: list[list[Any]], col_widths: list[int] | None = None
) -> str:
    """生成文本表格

    Args:
        headers: 表头列表
        rows: 数据行列表（每行是列表）
        col_widths: 各列宽度（可选）
    """
    if not rows:
        return "（无数据）"

    if col_widths is None:
        col_widths = []
        for i, h in enumerate(headers):
            max_w = len(str(h))
            for row in rows:
                if i < len(row):
                    # 中文字符占2个宽度
                    cell = str(row[i])
                    w = sum(2 if ord(c) > 127 else 1 for c in cell)
                    max_w = max(max_w, w)
            col_widths.append(min(max_w + 2, 30))

    def pad_cell(text: Any, width: int) -> str:
        s = str(text)
        cn_count = sum(1 for c in s if ord(c) > 127)
        return s + " " * max(0, width - len(s) - cn_count)

    # 表头
    header_line = "│ " + " │ ".join(
        pad_cell(h, col_widths[i]) for i, h in enumerate(headers)
    ) + " │"
    sep = "├─" + "─┼─".join("─" * w for w in col_widths) + "─┤"
    top = "┌─" + "─┬─".join("─" * w for w in col_widths) + "─┐"
    bottom = "└─" + "─┴─".join("─" * w for w in col_widths) + "─┘"

    lines = [top, header_line, sep]
    for row in rows:
        cells = []
        for i in range(len(headers)):
            val = row[i] if i < len(row) else ""
            cells.append(pad_cell(val, col_widths[i]))
        lines.append("│ " + " │ ".join(cells) + " │")
    lines.append(bottom)

    return "\n".join(lines)


def make_bar(label: str, value: Any, max_value: Any, width: int = 30) -> str:
    """生成文本进度条"""
    try:
        ratio = float(value) / float(max_value) if float(max_value) > 0 else 0
    except (ValueError, TypeError):
        ratio = 0
    ratio = min(ratio, 1.0)
    filled = int(width * ratio)
    bar = "█" * filled + "░" * (width - filled)
    return f"{label} [{bar}] {fmt_pct(ratio * 100)}"


def section_header(title: str, width: int = 50) -> str:
    """生成章节标题"""
    return f"\n{'━' * width}\n  {title}\n{'━' * width}"
