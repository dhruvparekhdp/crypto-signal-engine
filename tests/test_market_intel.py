"""Tests for the free, keyless MarketIntelCollector."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from collectors.market_intel import MarketIntelCollector


def _resp(status: int, payload):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = payload
    return r


@pytest.mark.asyncio
async def test_market_intel_refresh_parses_all_three_sources_and_delta_spread():
    async def fake_get(url, params=None):
        if "alternative.me" in url:
            return _resp(200, {"data": [{"value": "22", "value_classification": "Extreme Fear"}]})
        if "premiumIndex" in url:
            return _resp(200, {"markPrice": "50000.0", "lastFundingRate": "-0.0001"})
        if "globalLongShortAccountRatio" in url:
            return _resp(200, [{"longShortRatio": "1.85", "longAccount": "0.649"}])
        if "takerlongshortRatio" in url:
            return _resp(200, [{"buySellRatio": "0.82"}])
        return _resp(404, {})

    async def fake_post(url, json=None):
        return _resp(200, [
            {"universe": [{"name": "BTC"}, {"name": "ETH"}, {"name": "SOL"}]},
            [
                {"funding": "-0.00002", "openInterest": "12345.6", "markPx": "50010.0"},
                {"funding": "0.00001", "openInterest": "54321.0", "markPx": "2500.0"},
                {"funding": "-0.00003", "openInterest": "99999.0", "markPx": "60.5"},
            ],
        ])

    mock_client = AsyncMock()
    mock_client.get.side_effect = fake_get
    mock_client.post.side_effect = fake_post
    mock_cm = AsyncMock()
    mock_cm.__aenter__.return_value = mock_client
    mock_cm.__aexit__.return_value = False

    collector = MarketIntelCollector()
    with patch("collectors.market_intel.httpx.AsyncClient", return_value=mock_cm):
        out = await collector.refresh(delta_prices={"BTCUSDT": 50050.0})

    assert out["fear_greed"] == {"value": 22, "label": "Extreme Fear"}
    assert out["binance"]["BTCUSDT"]["long_short_ratio"] == 1.85
    assert out["binance"]["BTCUSDT"]["taker_buy_sell_ratio"] == 0.82
    assert out["delta_vs_binance_bps"]["BTCUSDT"] == pytest.approx(10.0)
    assert out["hyperliquid"]["SOLUSDT"]["mark_price"] == 60.5
    assert collector.latest == out
