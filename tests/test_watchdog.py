"""Tests for the engine stuck/idle watchdog and periodic Telegram alerts."""
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from analysis.crypto_state import CryptoState
from scheduler.runner import AppRunner
from storage.models import Base, CryptoSignalLog, PaperCycle, PaperPosition
from storage.repository import Repository


async def _make_db(idle_hours: float = 30.0, with_open_pos: bool = False):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC).replace(tzinfo=None)
    async with session_maker() as s:
        cycle = PaperCycle(
            status="running",
            wallet=5000.0,
            starting_wallet=5000.0,
            target_wallet=100000.0,
            peak_wallet=5000.0,
            leverage=10.0,
            stop_pct_of_margin=0.2,
            reward_risk=3.0,
            min_confidence=0.6,
            started_at=now - timedelta(hours=idle_hours),
        )
        s.add(cycle)
        await s.flush()
        if with_open_pos:
            s.add(PaperPosition(
                cycle_id=cycle.id,
                symbol="btcusdt",
                side="short",
                signal_price=50000.0,
                entry_price=50000.0,
                margin=500.0,
                leverage=5.0,
                coin_qty=0.05,
                usdt_inr=85.0,
                stop_price=53000.0,
                initial_stop_price=53000.0,
                target_price=41000.0,
                liq_price=59000.0,
                peak_price=50000.0,
                locked_roe=0.0,
                entry_fee=1.0,
                opened_at=now - timedelta(hours=1),
                expires_at=now + timedelta(days=6),
                trade_mode="swing",
            ))
        s.add(CryptoSignalLog(
            symbol="btcusdt", signal_type="swing_donchian", direction="short",
            trigger_description="test", confidence=0.8, current_price=50000.0,
            edge_pct=0.0, stake_pct=0.0, timeframe="4h", sentiment_score=0.0,
            target_price=41000.0, stop_loss=53000.0, indicators_summary="",
            trade_mode="swing", skip_reason="regime_wild_market", timestamp=now,
        ))
        await s.commit()
    return engine, session_maker


@pytest.mark.asyncio
async def test_watchdog_alerts_when_idle_and_rate_limits_then_recovers():
    eng1, sm = await _make_db(idle_hours=30.0, with_open_pos=False)
    runner = AppRunner()
    runner.notifier = AsyncMock()
    runner._regime_now = {"btc_vol_rank": 0.92, "btc_trend": "short", "mode": "on"}
    st = CryptoState(symbol="btcusdt", base_asset="BTC")
    st.current_price = 48000.0

    with patch("scheduler.runner.AsyncSessionFactory", sm), \
         patch("scheduler.runner.settings.paper_trading_enabled", True), \
         patch("scheduler.runner.settings.swing_enabled", True), \
         patch("scheduler.runner.settings.delta_only_mode", False), \
         patch("scheduler.runner.settings.watchdog_telegram_enabled", True), \
         patch("scheduler.runner.settings.watchdog_no_trade_hours", 24.0), \
         patch("scheduler.runner.settings.watchdog_alert_interval_minutes", 120):
        issues = await runner._check_stuck_and_alert(states=[st], priced=1)
        assert any("No trades opened" in i for i in issues)
        assert runner.notifier.send_text.call_count == 1
        msg = runner.notifier.send_text.call_args[0][0]
        assert "regime_wild_market: 1" in msg
        assert "0.92" in msg

        # Second call immediately: rate-limited, no duplicate alert
        await runner._check_stuck_and_alert(states=[st], priced=1)
        assert runner.notifier.send_text.call_count == 1

        # Simulate interval elapsed: re-sends
        runner._watchdog_last_alert_at -= 125 * 60
        await runner._check_stuck_and_alert(states=[st], priced=1)
        assert runner.notifier.send_text.call_count == 2

    # Now an open position exists -> issues clear -> recovery alert sent
    eng2, sm_open = await _make_db(idle_hours=30.0, with_open_pos=True)
    with patch("scheduler.runner.AsyncSessionFactory", sm_open), \
         patch("scheduler.runner.settings.paper_trading_enabled", True), \
         patch("scheduler.runner.settings.swing_enabled", True), \
         patch("scheduler.runner.settings.delta_only_mode", False), \
         patch("scheduler.runner.settings.watchdog_telegram_enabled", True), \
         patch("scheduler.runner.settings.watchdog_no_trade_hours", 24.0):
        issues2 = await runner._check_stuck_and_alert(states=[st], priced=1)
        assert issues2 == []
        assert runner.notifier.send_text.call_count == 3
        assert "Recovered" in runner.notifier.send_text.call_args[0][0]
    await eng1.dispose()
    await eng2.dispose()


@pytest.mark.asyncio
async def test_watchdog_alerts_on_swing_scan_errors():
    eng, sm = await _make_db(idle_hours=2.0, with_open_pos=True)
    runner = AppRunner()
    runner.notifier = AsyncMock()
    runner._swing_scan_errors = 3
    st = CryptoState(symbol="btcusdt", base_asset="BTC")
    st.current_price = 48000.0

    with patch("scheduler.runner.AsyncSessionFactory", sm), \
         patch("scheduler.runner.settings.paper_trading_enabled", True), \
         patch("scheduler.runner.settings.swing_enabled", True), \
         patch("scheduler.runner.settings.delta_only_mode", False), \
         patch("scheduler.runner.settings.watchdog_telegram_enabled", True):
        issues = await runner._check_stuck_and_alert(states=[st], priced=1)
        assert any("Swing scan failing" in i for i in issues)
        assert runner.notifier.send_text.call_count == 1
    await eng.dispose()
