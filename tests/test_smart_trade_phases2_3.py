"""Tests for Phase 2 (Bounded Futures Grid, TV Webhook) and Phase 3 (Risk Presets, Pyramiding)."""
from datetime import UTC, datetime, timedelta

from analysis.grid_sleeve import BoundedGridManager
from analysis.risk_presets import PRESETS, can_pyramid_winner, get_preset
from config.overrides import FIELDS
from config.settings import Settings


def test_bounded_grid_open_harvest_and_outer_stop():
    mgr = BoundedGridManager(fee_round_trip=0.001)
    now = datetime.now(UTC)

    # ADX >= 18 -> does not open
    assert mgr.tick("btcusdt", 100.0, adx=24.0, now=now) is None
    assert "btcusdt" not in mgr.grids

    # ADX < 18 -> opens grid [97, 103] with 6 levels (step = 1.0)
    ev = mgr.tick("btcusdt", 100.0, adx=14.0, now=now, band_pct=0.03, outer_stop_pct=0.015, n_levels=6, alloc_inr=100.0)
    assert ev is not None and ev["event"] == "grid_opened"

    # Price dips through 98.9 -> opens lot at 99.0 (target 100.0)
    mgr.tick("btcusdt", 98.9, adx=14.0, now=now + timedelta(minutes=1))
    assert len(mgr.grids["btcusdt"].open_lots) == 1

    # Price bounces to 100.1 -> harvests profit
    hev = mgr.tick("btcusdt", 100.1, adx=14.0, now=now + timedelta(minutes=2))
    assert hev is not None and hev["event"] == "grid_harvest"
    assert hev["net_inr"] > 0
    assert mgr.grids["btcusdt"].harvests == 1

    # Price crashes below outer stop (97 * 0.985 = 95.545) -> hard outer stop closes grid
    sev = mgr.tick("btcusdt", 95.0, adx=15.0, now=now + timedelta(minutes=3))
    assert sev is not None and sev["event"] == "grid_outer_stop"
    assert "btcusdt" not in mgr.grids


def test_bounded_grid_breakout_exit():
    mgr = BoundedGridManager()
    now = datetime.now(UTC)
    mgr.tick("ethusdt", 2000.0, adx=15.0, now=now)
    ev = mgr.tick("ethusdt", 2010.0, adx=23.0, now=now + timedelta(minutes=5))
    assert ev is not None and ev["event"] == "grid_breakout_exit"
    assert "ethusdt" not in mgr.grids


def test_winner_only_pyramiding_guard():
    # Losing trade -> refused
    ok, reason = can_pyramid_winner("short", 100.0, 110.0, 110.0, 102.0, "short", False)
    assert not ok and reason == "below_1r_profit"

    # In profit +1.2R, but stop NOT at breakeven -> refused
    ok, reason = can_pyramid_winner("short", 100.0, 110.0, 105.0, 88.0, "short", False)
    assert not ok and reason == "stop_not_at_breakeven"

    # In profit +1.2R AND stop locked at breakeven -> allowed
    ok, reason = can_pyramid_winner("short", 100.0, 110.0, 99.9, 88.0, "short", False)
    assert ok and reason == "ok"

    # Already pyramided -> refused
    ok, reason = can_pyramid_winner("short", 100.0, 110.0, 99.9, 88.0, "short", True)
    assert not ok and reason == "already_pyramided"


def test_presets_and_phase23_settings():
    for name in ("conservative", "balanced", "growth"):
        p = get_preset(name)
        assert p is not None
        for k in p["values"]:
            assert k in Settings.model_fields
    assert len(PRESETS) == 3

    override_keys = {f.key for f in FIELDS}
    for key in (
        "swing_grid_enabled", "swing_grid_symbols", "swing_grid_adx_max",
        "swing_grid_band_pct", "swing_grid_outer_stop_pct", "swing_grid_alloc_inr",
        "tv_webhook_enabled", "tv_webhook_secret",
        "pyramid_winners_enabled", "pyramid_add_r",
    ):
        assert key in Settings.model_fields
        assert key in override_keys
