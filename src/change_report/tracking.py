# -*- coding: utf-8 -*-
"""Per-stock special tracking profiles (tracking_profile.json)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

PROFILE_PATH = Path(__file__).with_name("tracking_profile.json")


@dataclass
class StockProfile:
    code: str
    name: str = ""
    keywords: List[str] = field(default_factory=list)
    related: List[List[str]] = field(default_factory=list)  # name spellings per related company
    eia: List[str] = field(default_factory=list)
    untracked: List[Dict[str, str]] = field(default_factory=list)
    mono: str = ""  # badge text before the name (monogram, not a logo)
    color: str = ""


@dataclass
class Profiles:
    stocks: Dict[str, StockProfile] = field(default_factory=dict)

    def get(self, code: str) -> StockProfile:
        return self.stocks.get(code) or StockProfile(code=code)

    def related_companies(self) -> Dict[str, List[List[str]]]:
        return {code: [list(names) for names in profile.related] for code, profile in self.stocks.items()
                if profile.related}

    def keywords_for(self, securities: List[Any]) -> Dict[str, List[str]]:
        """Watchlist name -> words that tie an article to it, matched by stock code."""
        return {
            security.name: [word for word in self.get(security.code).keywords if word != security.name]
            for security in securities
        }


def _spellings(item: Any) -> List[str]:
    """A related company: "GS칼텍스|지에스칼텍스" or a list of spellings."""
    names = item.split("|") if isinstance(item, str) else list(item or [])
    return [str(name).strip() for name in names if str(name).strip()]


def load_profiles(path: Optional[Path] = None) -> Profiles:
    data: Dict[str, Any] = json.loads(Path(path or PROFILE_PATH).read_text(encoding="utf-8"))
    stocks = {}
    for code, raw in (data.get("stocks") or {}).items():
        stocks[code] = StockProfile(
            code=code, name=raw.get("name", ""), keywords=list(raw.get("keywords") or []),
            related=[_spellings(item) for item in raw.get("related") or [] if _spellings(item)], eia=list(raw.get("eia") or []),
            untracked=[dict(item) for item in raw.get("untracked") or []],
            mono=str(raw.get("mono") or ""), color=str(raw.get("color") or ""),
        )
    return Profiles(stocks)
