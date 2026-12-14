"""Tests for Phase 1 SmartTrade controls & Limit-on-Retest."""
from datetime import UTC, datetime, timedelta

import pytest

from analysis.paper_trading import NO_SLIPPAGE, FeeModel, Side, open_position
from analysis.smart_entry import (
    RetestOrder,
    compute_retest_limit,
    should_expire_retest,
    should_fill_retest,
)
from config.overrides import FIELDS
from config.settings import Settings


def test_retest_limit_and_fill_long_and_short():
    # Long at 100, stop 90 -> dist 10 -> 10% retest limit = 99.0
    lim_l = compute_retest_limit(1, 100.0, 90.0, 0.10)
    assert lim_l == pytest.approx(99.0)
    # Short at 100, stop 110 -> dist 10 -> 15% retest limit = 101.5
    lim_s = compute_retest_limit(-1, 100.0, 110.0, 0.15)
    assert lim_s == pytest.approx(101.5)

    now = datetime.now(UTC)
    ord_l = RetestOrder(
        symbol="btcusdt", side=1, signal_type="swing_donchian", timeframe="4h",
        confidence=80, signal_price=100.0, entry_limit=lim_l, stop_price=90.0,
        target_price=130.0, margin=100.0, leverage=5.0, usdt_inr=85.0, lot_step=0.001,
        basis_bps=0.0, risk=0.01, created_at=now, expires_at=now + timedelta(minutes=120),
    )
    assert not should_fill_retest(ord_l, 100.0)
    assert should_fill_retest(ord_l, 98.9)
    assert should_expire_retest(ord_l, 107.6, now + timedelta(minutes=10), runaway_r=0.75) == "expired_runaway"
    assert should_expire_retest(ord_l, 100.0, now + timedelta(minutes=121)) == "expired_ttl"

    ord_s = RetestOrder(
        symbol="ethusdt", side=-1, signal_type="swing_ichimoku", timeframe="8h",
        confidence=80, signal_price=100.0, entry_limit=lim_s, stop_price=110.0,
        target_price=70.0, margin=100.0, leverage=5.0, usdt_inr=85.0, lot_step=0.01,
        basis_bps=0.0, risk=0.01, created_at=now, expires_at=now + timedelta(minutes=120),
    )
    assert not should_fill_retest(ord_s, 100.0)
    assert should_fill_retest(ord_s, 101.6)
    assert should_expire_retest(ord_s, 92.4, now + timedelta(minutes=10), runaway_r=0.75) == "expired_runaway"


def test_move_to_breakeven_and_partial_frac():
    fees = FeeModel(taker_pct=0.0005, maker_pct=0.0002)
    pos = open_position(
        symbol="tiausdt", side=Side.SHORT, entry_price=1.0, margin=100.0,
        leverage=5.0, fees=fees, stop_pct_of_margin=0.04, reward_risk=3.0,
        opened_at=datetime.now(UTC), stop_price=1.10, target_price=0.70,
        usdt_inr=85.0, lot_step=0.1, slippage=NO_SLIPPAGE, trade_mode="swing",
    )
    assert pos.move_to_breakeven(fees) is True
    assert pos.stop_price == pytest.approx(1.0 * (1 - fees.round_trip_pct()))
    # Idempotent when already at breakeven
    assert pos.move_to_breakeven(fees) is False

    orig_qty = pos.coin_qty
    credit, net = pos.scale_out_tp1(0.85, fees, frac=0.4)
    assert credit > 0
    assert net > 0
    assert pos.partial_closed is True
    assert 0 < pos.coin_qty < orig_qty
    assert abs(pos.coin_qty - orig_qty * 0.6) <= 0.1 + 1e-9


def test_phase1_settings_and_overrides():
    for key in ("swing_partial_tp_r", "swing_partial_tp_frac", "swing_breakeven_r",
                "swing_retest_entry_pct", "swing_retest_ttl_minutes"):
        assert key in Settings.model_fields
    override_keys = {f.key for f in FIELDS}
    for key in ("swing_partial_tp_r", "swing_partial_tp_frac", "swing_breakeven_r",
                "swing_retest_entry_pct", "swing_retest_ttl_minutes"):
        assert key in override_keys
