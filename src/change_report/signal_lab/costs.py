# -*- coding: utf-8 -*-
"""What a trade costs, and whether an edge is worth a trade.

The direction forecast is made every day. A buy or sell opinion is another matter: it is
worth giving only when the tested edge clears the cost of going in and out with room to spare.
"""

from __future__ import annotations

from typing import Any, Dict, Optional


def round_trip_pct(rules: Dict[str, Any]) -> float:
    """Percent lost to one buy and one sell: tax on the sale, commission and slippage on both sides."""
    costs = rules["costs"]
    return costs["sell_tax_pct"] + 2.0 * (costs["commission_pct_per_side"] + costs["slippage_pct_per_side"])


def action_threshold_pct(rules: Dict[str, Any]) -> float:
    return rules["action_multiple"] * round_trip_pct(rules)


def worth_trading(edge_pct: Optional[float], rules: Dict[str, Any]) -> bool:
    """True when the edge (percent, already signed in the technique's direction) clears the threshold."""
    return edge_pct is not None and edge_pct > action_threshold_pct(rules)
