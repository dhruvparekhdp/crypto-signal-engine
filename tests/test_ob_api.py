"""Order-Block flow API: Delta-primary payload builder + routes."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from aiohttp.test_utils import AioHTTPTestCase

from analysis.crypto_state import OHLCVCandle
from scheduler.ob_api import build_flow_payload, instrument_from_state


def _candle(ts: datetime, o: float, h: float, lo: float, c: float) -> OHLCVCandle:
    return OHLCVCandle(open=o, high=h, low=lo, close=c, volume=1.0, timestamp=ts)


def _state(**kwargs):
    now = datetime.now(UTC)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    defaults = dict(
        symbol="solusdt",
        base_asset="SOL",
        current_price=200.0,
        price_24h_ago=190.0,
        atr_14=2.0,
        rsi_14=62.0,
        oi_change_1h_pct=5.0,
        cvd_trend="bullish_delta",
        funding_rate_per_8h=0.0001,
        volume_24h=1e6,
        high_24h=205.0,
        low_24h=188.0,
        sentiment_score=0.2,
        last_tick_ms=1,
        candles_1h=[
            _candle(day + timedelta(hours=1), 190.0, 195.0, 189.0, 192.0),
            _candle(day + timedelta(hours=2), 192.0, 201.0, 191.0, 200.0),
        ],
        candles_1m=[],
        candles_5m=[],
    )
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


class TestObFlowBuilder:
    def test_ranks_bulls_and_bears(self):
        states = [
            _state(symbol="solusdt", base_asset="SOL", current_price=200, candles_1h=[
                _candle(datetime.now(UTC).replace(hour=0, minute=5, second=0, microsecond=0), 100, 110, 99, 105),
            ]),
            _state(symbol="dogeusdt", base_asset="DOGE", current_price=0.08, atr_14=0.001, rsi_14=38,
                   oi_change_1h_pct=3, cvd_trend="bearish_delta", candles_1h=[
                _candle(datetime.now(UTC).replace(hour=0, minute=5, second=0, microsecond=0), 0.10, 0.11, 0.07, 0.09),
            ]),
            _state(symbol="btcusdt", base_asset="BTC", current_price=100, atr_14=1, candles_1h=[
                _candle(datetime.now(UTC).replace(hour=0, minute=5, second=0, microsecond=0), 100, 101, 99, 100),
            ]),
        ]
        # Force session opens via candles
        payload = build_flow_payload(states, meta={"delta_live": False})
        assert payload["primary_venue"] == "delta"
        assert payload["secondary_venue"] == "binance"
        assert payload["currency"] == "$"
        assert payload["cry002"]["delta_live"] is False
        syms = {i["sym"]: i for i in payload["instruments"]}
        assert "SOLUSDT" in syms
        assert syms["SOLUSDT"]["side"] == "bull"
        assert syms["DOGEUSDT"]["side"] == "bear"
        assert syms["SOLUSDT"]["narrative"] == "LAYER 1"
        assert syms["DOGEUSDT"]["narrative"] == "MEME"
        assert payload["breadth"]["bullish"] >= 1
        assert payload["breadth"]["bearish"] >= 1

    def test_oi_buildup_label(self):
        bull = instrument_from_state(
            _state(current_price=110, oi_change_1h_pct=4, candles_1h=[
                _candle(datetime.now(UTC).replace(hour=1, minute=0, second=0, microsecond=0), 100, 112, 99, 110),
            ]),
            rank=1, side="bull",
        )
        assert "LONG" in bull["oi_label"]
        assert bull["source"] == "delta"
        assert 1 <= bull["conv"] <= 99


class TestObRoutes(AioHTTPTestCase):
    async def get_application(self):
        from aiohttp import web
        from scheduler.ob_api import register

        store = MagicMock()
        store.get_all = AsyncMock(return_value=[
            _state(symbol="ethusdt", base_asset="ETH", current_price=3500, atr_14=40, candles_1h=[
                _candle(datetime.now(UTC).replace(hour=1, minute=0, second=0, microsecond=0), 3400, 3550, 3380, 3500),
            ]),
        ])
        runner = MagicMock()
        runner.crypto_store = store
        runner.get_status = MagicMock(return_value={"crypto": {"delta_ws": {"connected": True}}})

        app = web.Application()
        register(app, runner)
        return app

    async def test_flow_endpoint(self):
        resp = await self.client.get("/api/ob/flow")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["primary_venue"], "delta")
        self.assertGreaterEqual(data["instrument_count"], 1)
        self.assertEqual(data["instruments"][0]["sym"], "ETHUSDT")

    async def test_meta_endpoint(self):
        resp = await self.client.get("/api/ob/meta")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["ui"], "/ob")
        self.assertEqual(data["ui_v2"], "/ob/v2")
        self.assertIn("cry002", data)

    async def test_ob_page_served(self):
        resp = await self.client.get("/ob")
        self.assertEqual(resp.status, 200)
        body = await resp.text()
        self.assertIn("Order-Block", body)
        self.assertIn("obVersionSelect", body)

    async def test_ob_v2_page_served(self):
        resp = await self.client.get("/ob/v2")
        self.assertEqual(resp.status, 200)
        body = await resp.text()
        self.assertIn("Order-Block", body)
        self.assertIn("ob-v2", body)
        self.assertIn("obVersionSelect", body)
