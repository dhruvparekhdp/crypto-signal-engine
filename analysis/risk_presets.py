"""Phase 3: Risk Preset Profiles & Winner-Only Pyramiding Guard."""
from __future__ import annotations

PRESETS: dict[str, dict] = {
    "conservative": {
        "label": "Conservative (0.5% risk, 3x max, early BE)",
        "values": {
            "swing_risk_pct": 0.005,
            "swing_risk_min": 0.0025,
            "swing_max_leverage": 3.0,
            "swing_breakeven_r": 0.75,
            "swing_partial_tp_r": 1.5,
            "swing_partial_tp_frac": 0.5,
            "swing_retest_entry_pct": 0.10,
        },
    },
    "balanced": {
        "label": "Balanced (1.0% risk, 5x max, 2R partial)",
        "values": {
            "swing_risk_pct": 0.010,
            "swing_risk_min": 0.005,
            "swing_max_leverage": 5.0,
            "swing_breakeven_r": 1.0,
            "swing_partial_tp_r": 2.0,
            "swing_partial_tp_frac": 0.5,
            "swing_retest_entry_pct": 0.0,
        },
    },
    "growth": {
        "label": "Growth (1.5% risk, 8x max, full runner)",
        "values": {
            "swing_risk_pct": 0.015,
            "swing_risk_min": 0.0075,
            "swing_max_leverage": 8.0,
            "swing_breakeven_r": 0.0,
            "swing_partial_tp_r": 2.0,
            "swing_partial_tp_frac": 0.4,
            "swing_retest_entry_pct": 0.0,
        },
    },
}


def get_preset(name: str) -> dict | None:
    return PRESETS.get(str(name).strip().lower())


def can_pyramid_winner(
    pos_side: str,
    entry_price: float,
    init_stop: float,
    current_stop: float,
    current_price: float,
    sig_direction: str,
    already_pyramided: bool,
) -> tuple[bool, str]:
    """Allow a single add-on ONLY when the open trade is already locked at breakeven+ and >= +1R.

    Never averages down on a losing position (explicit anti-Martingale rule).
    """
    if already_pyramided:
        return False, "already_pyramided"
    if pos_side != sig_direction:
        return False, "opposite_direction"
    risk = abs(entry_price - init_stop)
    if risk <= 0 or entry_price <= 0 or current_price <= 0:
        return False, "invalid_risk"
    s = 1 if pos_side == "long" else -1
    r_now = s * (current_price - entry_price) / risk
    if r_now < 1.0:
        return False, "below_1r_profit"
    locked_r = s * (current_stop - entry_price) / risk
    if locked_r < -0.02:
        return False, "stop_not_at_breakeven"
    return True, "ok"
