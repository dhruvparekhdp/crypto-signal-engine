"""
Free, keyless market intelligence collector:
  1. Alternative.me Fear & Greed Index (0-100 daily crowd gauge)
  2. Binance Futures public positioning (Long/Short account ratio, Taker Buy/Sell ratio,
     Mark Price & Funding Rate for BTC/ETH/SOL — compared against Delta India live prices)
  3. Hyperliquid public info API (decentralized perp funding & open interest cross-check)

All sources are 100% free and require no API keys. Failures degrade gracefully to partial data.
"""
from __future__ import annotations

import time
from typing import Any

import httpx
import structlog

log = structlog.get_logger()

FNG_URL = "https://api.alternative.me/fng/"
BINANCE_FAPI = "https://fapi.binance.com"
HYPERLIQUID_INFO = "https://api.hyperliquid.xyz/info"
TRACKED_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")


class MarketIntelCollector:
    """Fetches and caches free cross-venue positioning, sentiment, and funding data."""

    def __init__(self) -> None:
        self.latest: dict[str, Any] = {}
        self.last_updated: float = 0.0

    async def refresh(self, delta_prices: dict[str, float] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        """Pull Fear & Greed, Binance Futures ratios/funding, and Hyperliquid perp context."""
        from collectors.source_health import watching

        out: dict[str, Any] = {
            "updated_at": int(time.time()),
            "fear_greed": None,
            "binance": {},
            "hyperliquid": {},
            "delta_vs_binance_bps": {},
        }
        async with httpx.AsyncClient(timeout=timeout) as client:
            # 1. Alternative.me Fear & Greed
            async with watching("market_intel:fear_greed") as outcome:
                try:
                    r = await client.get(FNG_URL, params={"limit": 1})
                    if r.status_code == 200:
                        rows = r.json().get("data") or []
                        if rows:
                            out["fear_greed"] = {
                                "value": int(rows[0]["value"]),
                                "label": str(rows[0].get("value_classification", "")),
                            }
                            outcome["ok"] = True
                        else:
                            outcome["error"] = "empty"
                    else:
                        outcome["error"] = f"HTTP {r.status_code}"
                except Exception as exc:  # noqa: BLE001
                    outcome["error"] = str(exc)[:120]

            # 2. Binance Futures public positioning & premiumIndex
            async with watching("market_intel:binance_futures") as outcome:
                try:
                    for sym in TRACKED_SYMBOLS:
                        entry: dict[str, Any] = {}
                        p_res = await client.get(f"{BINANCE_FAPI}/fapi/v1/premiumIndex", params={"symbol": sym})
                        if p_res.status_code == 200:
                            pd = p_res.json()
                            b_mark = float(pd.get("markPrice") or 0.0)
                            entry["mark_price"] = b_mark
                            entry["funding_rate"] = float(pd.get("lastFundingRate") or 0.0)
                            if delta_prices and b_mark > 0:
                                d_px = float(delta_prices.get(sym) or delta_prices.get(sym.lower()) or 0.0)
                                if d_px > 0:
                                    out["delta_vs_binance_bps"][sym] = round((d_px - b_mark) / b_mark * 1e4, 2)
                        ls_res = await client.get(
                            f"{BINANCE_FAPI}/futures/data/globalLongShortAccountRatio",
                            params={"symbol": sym, "period": "4h", "limit": 1},
                        )
                        if ls_res.status_code == 200 and ls_res.json():
                            row = ls_res.json()[0]
                            entry["long_short_ratio"] = float(row.get("longShortRatio") or 0.0)
                            entry["long_account_pct"] = round(float(row.get("longAccount") or 0.0) * 100, 1)
                        tk_res = await client.get(
                            f"{BINANCE_FAPI}/futures/data/takerlongshortRatio",
                            params={"symbol": sym, "period": "4h", "limit": 1},
                        )
                        if tk_res.status_code == 200 and tk_res.json():
                            entry["taker_buy_sell_ratio"] = float(tk_res.json()[0].get("buySellRatio") or 0.0)
                        if entry:
                            out["binance"][sym] = entry
                    if out["binance"]:
                        outcome["ok"] = True
                    else:
                        outcome["error"] = "no binance data"
                except Exception as exc:  # noqa: BLE001
                    outcome["error"] = str(exc)[:120]

            # 3. Hyperliquid public perp funding & OI
            async with watching("market_intel:hyperliquid") as outcome:
                try:
                    r = await client.post(HYPERLIQUID_INFO, json={"type": "metaAndAssetCtxs"})
                    if r.status_code == 200:
                        data = r.json()
                        if isinstance(data, list) and len(data) >= 2:
                            universe = (data[0] or {}).get("universe") or []
                            ctxs = data[1] or []
                            wanted = {"BTC", "ETH", "SOL"}
                            for meta, ctx in zip(universe, ctxs):
                                coin = str((meta or {}).get("name", ""))
                                if coin in wanted:
                                    out["hyperliquid"][f"{coin}USDT"] = {
                                        "funding_1h": float(ctx.get("funding") or 0.0),
                                        "open_interest": float(ctx.get("openInterest") or 0.0),
                                        "mark_price": float(ctx.get("markPx") or 0.0),
                                    }
                        outcome["ok"] = bool(out["hyperliquid"])
                    else:
                        outcome["error"] = f"HTTP {r.status_code}"
                except Exception as exc:  # noqa: BLE001
                    outcome["error"] = str(exc)[:120]

        self.latest = out
        self.last_updated = time.time()
        return out
