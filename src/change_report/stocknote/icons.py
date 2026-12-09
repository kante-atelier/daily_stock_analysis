# -*- coding: utf-8 -*-
"""Small inline SVG icons for the note (no image files, no fonts, no logos).

Verdicts, market mood ("증시 날씨"), news sections and stock monograms. Every
icon is drawn here so the PDF looks the same on any machine.
"""

from __future__ import annotations

import html
from typing import Any, Dict, List, Optional, Tuple

UP, DOWN = "#c62828", "#1e5bc6"  # Korean convention: red up, blue down
GRAY, AMBER = "#6b7280", "#b7791f"

# verdict -> (color, meaning shown in the legend)
VERDICTS: Dict[str, Tuple[str, str]] = {
    "상승": (UP, "코스피보다 나을 듯"),
    "중립": (GRAY, "코스피와 비슷"),
    "하락": (DOWN, "코스피보다 못할 듯"),
    "보류": (AMBER, "판단 안 함(채점 제외)"),
}
CONFIDENCE_DOTS = {"낮음": 1, "보통": 2, "높음": 3}

# (lower bound of KOSPI daily change %, key, label). First match from the top wins.
MOOD_SCALE: Tuple[Tuple[float, str, str], ...] = (
    (1.5, "sun", "맑음"),
    (0.3, "partly", "구름 조금"),
    (-0.3, "cloud", "흐림"),
    (-1.5, "rain", "비"),
    (float("-inf"), "storm", "천둥 번개"),
)
MOOD_RANGE = {
    "sun": "+1.5% 이상", "partly": "+0.3 ~ +1.5%", "cloud": "-0.3 ~ +0.3%",
    "rain": "-1.5 ~ -0.3%", "storm": "-1.5% 이하",
}


def mood_for(change_pct: Optional[float]) -> Dict[str, str]:
    if change_pct is None:
        return {"key": "unknown", "label": "자료 없음"}
    for floor, key, label in MOOD_SCALE:
        if change_pct >= floor:
            return {"key": key, "label": label}
    return {"key": "storm", "label": "천둥 번개"}


def _svg(body: str, size: float, view: int = 24, cls: str = "icon") -> str:
    return (f'<svg class="{cls}" width="{size}mm" height="{size}mm" viewBox="0 0 {view} {view}" '
            f'xmlns="http://www.w3.org/2000/svg" aria-hidden="true">{body}</svg>')


def verdict_icon(verdict: str, size: float = 4.2) -> str:
    color = VERDICTS.get(verdict, (GRAY, ""))[0]
    disc = f'<circle cx="12" cy="12" r="11" fill="{color}"/>'
    white = 'stroke="#fff" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" fill="none"'
    glyph = {
        "상승": f'<path d="M12 18V6M6.5 11.5L12 6l5.5 5.5" {white}/>',
        "하락": f'<path d="M12 6v12M6.5 12.5L12 18l5.5-5.5" {white}/>',
        "중립": f'<path d="M6 12h12M14.5 8.5L18 12l-3.5 3.5M9.5 8.5L6 12l3.5 3.5" {white}/>',
        "보류": '<rect x="8" y="7" width="2.8" height="10" rx="1" fill="#fff"/>'
                '<rect x="13.2" y="7" width="2.8" height="10" rx="1" fill="#fff"/>',
    }.get(verdict, '<circle cx="12" cy="12" r="2.5" fill="#fff"/>')
    return _svg(disc + glyph, size)


def confidence_dots(confidence: str) -> str:
    filled = CONFIDENCE_DOTS.get(confidence, 0)
    if not filled:
        return ""
    dots = "".join(
        f'<circle cx="{4 + i * 8}" cy="4" r="3" fill="{"#374151" if i < filled else "none"}" stroke="#374151" stroke-width="1"/>'
        for i in range(3)
    )
    return (f'<svg class="dots" width="6.5mm" height="2.2mm" viewBox="0 0 24 8" xmlns="http://www.w3.org/2000/svg" '
            f'aria-label="확신 {html.escape(confidence)}">{dots}</svg>')


def _sun(cx: float, cy: float, r: float) -> str:
    rays = "".join(
        f'<line x1="{cx}" y1="{cy - r - 1.5}" x2="{cx}" y2="{cy - r - 3.5}" transform="rotate({angle} {cx} {cy})"/>'
        for angle in range(0, 360, 45)
    )
    return (f'<g stroke="#f59e0b" stroke-width="1.6" stroke-linecap="round">{rays}</g>'
            f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="#fbbf24"/>')


_CLOUD = '<path d="M7 18h10.5a4 4 0 0 0 .4-8 5.5 5.5 0 0 0-10.6 1.4A3.3 3.3 0 0 0 7 18z" fill="{fill}"/>'


def mood_icon(key: str, size: float = 11) -> str:
    if key == "sun":
        body = _sun(12, 12, 5)
    elif key == "partly":
        body = _sun(9, 9, 3.8) + _CLOUD.format(fill="#cbd5e1").replace("M7 18", "M8 20").replace("h10.5", "h10.5")
    elif key == "cloud":
        body = _CLOUD.format(fill="#9ca3af")
    elif key == "rain":
        body = (_CLOUD.format(fill="#6b7280").replace("M7 18", "M7 15").replace("18h", "15h")
                + '<g stroke="#1e5bc6" stroke-width="1.6" stroke-linecap="round">'
                '<line x1="9" y1="18" x2="8" y2="21"/><line x1="13" y1="18" x2="12" y2="21"/>'
                '<line x1="17" y1="18" x2="16" y2="21"/></g>')
        body = _svg_cloud_shift(body)
    elif key == "storm":
        body = (_svg_cloud_shift(_CLOUD.format(fill="#4b5563"))
                + '<path d="M12.5 15.5l-2.5 4h2.5l-1.5 3.5 4-5h-2.6l1.6-2.5z" fill="#f59e0b"/>')
    else:
        body = ('<circle cx="12" cy="12" r="10" fill="none" stroke="#9ca3af" stroke-width="1.5"/>'
                '<text x="12" y="16.5" text-anchor="middle" font-size="12" fill="#9ca3af">?</text>')
    return _svg(body, size, cls="mood")


def _svg_cloud_shift(body: str) -> str:
    """Move the cloud up a little so rain or lightning fits under it."""
    return body.replace('<path d="M7 18h10.5', '<path transform="translate(0 -3)" d="M7 18h10.5', 1)


SECTIONS: Dict[str, Tuple[str, str]] = {
    # key -> (color, svg body)
    "내 종목": ("#b7791f", '<path d="M12 3l2.7 5.6 6.1.9-4.4 4.3 1 6.1L12 17l-5.4 2.9 1-6.1-4.4-4.3 6.1-.9z" fill="{c}"/>'),
    "시장·거시": ("#2f5d8a", '<path d="M3 19h18M5 16l4-5 4 3 6-8" stroke="{c}" stroke-width="2.2" fill="none" '
                         'stroke-linecap="round" stroke-linejoin="round"/>'),
    "업종·산업": ("#6d5b97", '<path d="M3 20V10l5 3V10l5 3V6l3 2v12z M17 20V4h3v16z" fill="{c}"/>'),
    "정책·규제": ("#2e7d5b", '<path d="M3 9l9-5 9 5z M5 10h2v8H5z M11 10h2v8h-2z M17 10h2v8h-2z M3 19h18v2H3z" fill="{c}"/>'),
    "해외": ("#0f766e", '<circle cx="12" cy="12" r="9" fill="none" stroke="{c}" stroke-width="1.8"/>'
                      '<path d="M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18" fill="none" stroke="{c}" stroke-width="1.5"/>'),
    "방송": ("#b42318", '<rect x="3" y="5" width="18" height="13" rx="3" fill="{c}"/><path d="M10 8.5v6l5-3z" fill="#fff"/>'),
}
SECTION_ORDER: List[str] = ["내 종목", "시장·거시", "업종·산업", "정책·규제", "해외", "방송"]


def section_icon(key: str, size: float = 4.6) -> str:
    color, body = SECTIONS.get(key, SECTIONS["시장·거시"])
    return _svg(body.replace("{c}", color), size)


def monogram(text: str, color: str, size: float = 6.2) -> str:
    """A round badge with a short name (not a company logo)."""
    text = html.escape(text or "?")
    font = 10 if len(text) <= 1 else (8.2 if len(text) == 2 else 6.4)
    return (f'<svg class="mono" width="{size}mm" height="{size}mm" viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg" '
            f'aria-hidden="true"><circle cx="12" cy="12" r="12" fill="{html.escape(color)}"/>'
            f'<text x="12" y="12" dy=".36em" text-anchor="middle" font-size="{font}" font-weight="700" fill="#fff" '
            f'font-family="Pretendard, Apple SD Gothic Neo, sans-serif">{text}</text></svg>')


def default_monogram(name: str) -> str:
    """First Latin letters (SK, GS) or the first Korean syllable."""
    latin = ""
    for char in name:
        if char.isascii() and char.isalpha():
            latin += char
        else:
            break
    return latin[:2] if latin else name[:1]


def sparkline(values: List[float], *, color: str, base: Optional[List[float]] = None, width: float = 22,
              height: float = 7) -> str:
    """Tiny line of cumulative % (optional grey base line, e.g. KOSPI). Numbers come from charts.py."""
    series = [values] + ([base] if base else [])
    flat = [value for line in series for value in line if value is not None]
    if len(values) < 2 or not flat:
        return ""
    low, high = min(flat + [0.0]), max(flat + [0.0])
    span = (high - low) or 1.0
    vw, vh = 100.0, 30.0

    def points(line: List[float]) -> str:
        step = vw / (len(line) - 1)
        return " ".join(f"{i * step:.1f},{vh - 2 - (value - low) / span * (vh - 4):.1f}" for i, value in enumerate(line))

    zero = vh - 2 - (0 - low) / span * (vh - 4)
    parts = [f'<line x1="0" y1="{zero:.1f}" x2="{vw}" y2="{zero:.1f}" stroke="#e5e7eb" stroke-width="1"/>']
    if base:
        parts.append(f'<polyline points="{points(base)}" fill="none" stroke="#c0c4cc" stroke-width="1.4"/>')
    parts.append(f'<polyline points="{points(values)}" fill="none" stroke="{color}" stroke-width="2"/>')
    return (f'<svg class="spark" width="{width}mm" height="{height}mm" viewBox="0 0 {vw:.0f} {vh:.0f}" '
            f'preserveAspectRatio="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">{"".join(parts)}</svg>')


def change_class(value: Optional[float]) -> str:
    if value is None:
        return "flat"
    return "up" if value > 0 else ("down" if value < 0 else "flat")


def legend_rows() -> List[Dict[str, Any]]:
    return [{"verdict": verdict, "meaning": meaning} for verdict, (_color, meaning) in VERDICTS.items()]


def burst(lines: List[str], size: float = 30, fill: str = "#ffe600", stroke: str = "#111", color: str = "#e60012") -> str:
    """POP-style starburst sticker (Don Quijote-like price-tag energy) with 1-2 short lines."""
    import math

    points = []
    for i in range(32):
        radius = 50 if i % 2 == 0 else 39
        angle = math.pi * 2 * i / 32
        points.append(f"{50 + radius * math.cos(angle):.1f},{50 + radius * math.sin(angle):.1f}")
    text = "".join(
        f'<text x="50" y="{50 + (i - (len(lines) - 1) / 2) * 15:.1f}" dy=".35em" text-anchor="middle" '
        f'font-size="{15 if len(line) <= 4 else 12}" fill="{color}" class="pop-font">{html.escape(line)}</text>'
        for i, line in enumerate(lines)
    )
    return (f'<svg class="burst" width="{size}mm" height="{size}mm" viewBox="0 0 100 100" xmlns="http://www.w3.org/2000/svg" '
            f'aria-hidden="true"><polygon points="{" ".join(points)}" fill="{fill}" stroke="{stroke}" stroke-width="2.5" '
            f'stroke-linejoin="round"/>{text}</svg>')
