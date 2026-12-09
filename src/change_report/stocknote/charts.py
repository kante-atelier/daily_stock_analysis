# -*- coding: utf-8 -*-
"""Chart data computed by code from raw price rows, and a dependency-free SVG renderer.

The note stores chart data (numbers), never pictures; the renderer draws them.
"""

from __future__ import annotations

import html
import math
from typing import Any, Dict, List, Optional, Sequence

RELATIVE_SESSIONS = 20
BOLLINGER_WINDOW = 20
BOLLINGER_K = 2.0
BOLLINGER_SHOWN = 40
PALETTE = ("#2f5d8a", "#b5651d", "#8a8f98", "#8a8f98")


def _closes(frame: Any) -> List[tuple]:
    if frame is None or len(frame) == 0 or "Close" not in getattr(frame, "columns", []):
        return []
    rows = frame[frame["Close"].notna()].sort_index()
    return [(index.date().isoformat() if hasattr(index, "date") else str(index), float(close))
            for index, close in rows["Close"].items()]


def relative_chart(stock_frame: Any, index_frame: Any, stock_name: str, index_name: str = "코스피",
                   sessions: int = RELATIVE_SESSIONS) -> Optional[Dict[str, Any]]:
    """Cumulative % change of the stock and the index over the same last N sessions."""
    stock = dict(_closes(stock_frame))
    index = dict(_closes(index_frame))
    days = sorted(set(stock) & set(index))[-(sessions + 1):]
    if len(days) < 3:
        return None
    base_s, base_i = stock[days[0]], index[days[0]]
    if not base_s or not base_i:
        return None
    return {
        "type": "line",
        "title": f"최근 {len(days) - 1}거래일 누적 등락률: {stock_name} vs {index_name}(가격지수)",
        "unit": "%",
        "x": days,
        "series": [
            {"name": stock_name, "values": [round((stock[day] / base_s - 1) * 100, 4) for day in days]},
            {"name": index_name, "values": [round((index[day] / base_i - 1) * 100, 4) for day in days]},
        ],
        "source": "시세 원자료로 코드가 계산",
    }


def bollinger_chart(frame: Any, name: str, window: int = BOLLINGER_WINDOW, k: float = BOLLINGER_K,
                    shown: int = BOLLINGER_SHOWN) -> Optional[Dict[str, Any]]:
    rows = _closes(frame)
    if len(rows) < window + 2:
        return None
    days, closes = [day for day, _ in rows], [close for _, close in rows]
    mid, upper, lower = [], [], []
    for end in range(window, len(closes) + 1):
        part = closes[end - window:end]
        mean = sum(part) / window
        std = math.sqrt(sum((value - mean) ** 2 for value in part) / window)
        mid.append(mean)
        upper.append(mean + k * std)
        lower.append(mean - k * std)
    days, closes = days[window - 1:], closes[window - 1:]
    cut = max(0, len(days) - shown)
    return {
        "type": "line",
        "title": f"{name} 종가와 볼린저 밴드({window}일 평균 ± 표준편차 {k:g}배)",
        "unit": "원",
        "x": days[cut:],
        "series": [
            {"name": "종가", "values": [round(value, 2) for value in closes[cut:]]},
            {"name": f"{window}일 평균", "values": [round(value, 2) for value in mid[cut:]]},
            {"name": "위 띠", "values": [round(value, 2) for value in upper[cut:]], "dashed": True},
            {"name": "아래 띠", "values": [round(value, 2) for value in lower[cut:]], "dashed": True},
        ],
        "source": "시세 원자료로 코드가 계산",
    }


def _fmt(value: float, unit: str) -> str:
    if unit == "%":
        return f"{value:+.1f}%"
    return f"{value:,.0f}"


def render_svg(chart: Dict[str, Any], width: int = 420, height: int = 210) -> str:
    """Small line chart as inline SVG (prints sharply in the PDF)."""
    series: Sequence[Dict[str, Any]] = chart.get("series") or []
    values = [value for item in series for value in item.get("values", []) if value is not None]
    x = chart.get("x") or []
    if not values or len(x) < 2:
        return ""
    left, right, top, bottom = 52, 10, 12, 34
    low, high = min(values), max(values)
    if math.isclose(low, high):
        low, high = low - 1, high + 1
    pad = (high - low) * 0.08
    low, high = low - pad, high + pad
    plot_w, plot_h = width - left - right, height - top - bottom

    def px(i: int) -> float:
        return left + plot_w * i / (len(x) - 1)

    def py(value: float) -> float:
        return top + plot_h * (high - value) / (high - low)

    unit = chart.get("unit", "")
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" class="chart" role="img">']
    for step in range(5):
        value = low + (high - low) * step / 4
        y = py(value)
        parts.append(f'<line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" class="grid"/>')
        parts.append(f'<text x="{left - 4}" y="{y + 3:.1f}" class="axis" text-anchor="end">{html.escape(_fmt(value, unit))}</text>')
    if unit == "%" and low < 0 < high:
        parts.append(f'<line x1="{left}" y1="{py(0):.1f}" x2="{width - right}" y2="{py(0):.1f}" class="zero"/>')
    for i in (0, len(x) - 1):
        anchor = "start" if i == 0 else "end"
        parts.append(f'<text x="{px(i):.1f}" y="{height - bottom + 14}" class="axis" text-anchor="{anchor}">{html.escape(str(x[i])[5:])}</text>')
    legend_x = left
    for number, item in enumerate(series):
        color = PALETTE[number % len(PALETTE)]
        points = " ".join(
            f"{px(i):.1f},{py(value):.1f}" for i, value in enumerate(item.get("values", [])) if value is not None
        )
        dash = ' stroke-dasharray="4 3"' if item.get("dashed") else ""
        width_attr = "1.2" if item.get("dashed") else "2"
        parts.append(f'<polyline points="{points}" fill="none" stroke="{color}" stroke-width="{width_attr}"{dash}/>')
        label = html.escape(str(item.get("name", "")))
        parts.append(f'<rect x="{legend_x}" y="{height - 12}" width="10" height="3" fill="{color}"/>')
        parts.append(f'<text x="{legend_x + 14}" y="{height - 8}" class="legend">{label}</text>')
        legend_x += 24 + 9 * len(str(item.get("name", "")))
    parts.append("</svg>")
    return "".join(parts)
