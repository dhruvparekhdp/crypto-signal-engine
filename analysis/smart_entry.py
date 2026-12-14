"""SmartTrade Phase 1 entry helpers: Limit-on-Retest (pullback limit entry)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass
class RetestOrder:
    """Pending pullback limit entry queued after a swing signal passes all guards."""

    symbol: str
    side: int                       # +1 long, -1 short
    signal_type: str
    timeframe: str
    confidence: int
    signal_price: float
    entry_limit: float
    stop_price: float
    target_price: float
    margin: float
    leverage: float
    usdt_inr: float
    lot_step: float
    basis_bps: float
    risk: float
    created_at: datetime
    expires_at: datetime
    rating: dict | None = None
    verdict_tag: str = ""
    bar_close_price: float = 0.0
    bar_close_ms: int = 0
    log_id: int | None = None
    risk_reason: str = ""
    mirror: bool = False


def compute_retest_limit(side: int, price: float, stop: float, retest_pct: float) -> float:
    """Compute pullback limit price at `retest_pct` of stop distance into the bar."""
    if price <= 0 or retest_pct <= 0:
        return price
    dist = abs(price - stop)
    if dist <= 0:
        return price
    frac = min(max(retest_pct, 0.0), 0.5)
    return price - side * dist * frac


def should_fill_retest(order: RetestOrder, current_price: float) -> bool:
    """Return True when live price touches or betters the retest limit price."""
    if current_price <= 0 or order.entry_limit <= 0:
        return False
    if order.side > 0:
        return current_price <= order.entry_limit
    return current_price >= order.entry_limit


def should_expire_retest(
    order: RetestOrder,
    current_price: float,
    now: datetime,
    runaway_r: float = 0.75,
) -> str | None:
    """Return expiry reason if TTL elapsed or price ran away without retesting, else None."""
    if now >= order.expires_at:
        return "expired_ttl"
    if current_price > 0 and runaway_r > 0:
        dist = abs(order.signal_price - order.stop_price)
        if dist > 0:
            moved_r = order.side * (current_price - order.signal_price) / dist
            if moved_r >= runaway_r:
                return "expired_runaway"
    return None
