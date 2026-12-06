"""
Order-Block Flow Terminal API + static page.

Delta India is the primary market-data venue; Binance fields (OI, CVD proxies)
are secondary overlays when present. Read-only — does not touch live-order gates.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from aiohttp import web

_UI_ROOT = Path(__file__).resolve().parents[1] / "ob-terminal-ui"
_INDEX = _UI_ROOT / "index.html"
_INDEX_V2 = _UI_ROOT / "v2.html"

# CoinGecko-style narrative buckets for the seeded watchlist + common alts.
# Unknown symbols fall back to "OTHER".
NARRATIVE_BY_SYMBOL: dict[str, str] = {
    "BTCUSDT": "BTC ECO",
    "ETHUSDT": "LAYER 1",
    "SOLUSDT": "LAYER 1",
    "BNBUSDT": "CEX TOKEN",
    "DOGEUSDT": "MEME",
    "XRPUSDT": "PAYMENT",
    "ADAUSDT": "LAYER 1",
    "AVAXUSDT": "LAYER 1",
    "LINKUSDT": "ORACLE",
    "SUIUSDT": "LAYER 1",
    "BCHUSDT": "PAYMENT",
    "LTCUSDT": "PAYMENT",
    "DOTUSDT": "LAYER 1",
    "NEARUSDT": "LAYER 1",
    "APTUSDT": "LAYER 1",
    "ARBUSDT": "LAYER 2",
    "OPUSDT": "LAYER 2",
    "AAVEUSDT": "DEFI",
    "UNIUSDT": "DEFI",
    "PEPEUSDT": "MEME",
    "WIFUSDT": "MEME",
    "FETUSDT": "AI AGENTS",
    "RENDERUSDT": "AI AGENTS",
    "TAOUSDT": "AI AGENTS",
    "ONDOUSDT": "RWA",
    "FILUSDT": "STORAGE",
    "ARUSDT": "DEPIN",
}


def _badge(sym: str) -> str:
    base = sym.upper().removesuffix("USDT").removesuffix("USD")
    return (base[:2] or "??").upper()


def _session_pct(state) -> float:
    """UTC-session % change when candles exist; else 24h change."""
    price = float(getattr(state, "current_price", 0) or 0)
    if price <= 0:
        return 0.0
    now = datetime.now(UTC)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    candles = getattr(state, "candles_1h", None) or getattr(state, "candles_1m", None) or []
    open_px = None
    for c in candles:
        ts = getattr(c, "timestamp", None)
        if ts is None:
            continue
        if getattr(ts, "tzinfo", None) is None:
            ts = ts.replace(tzinfo=UTC)
        if ts >= day_start:
            open_px = float(getattr(c, "open", 0) or 0)
            break
    if open_px and open_px > 0:
        return ((price - open_px) / open_px) * 100.0
    return float(getattr(state, "price_change_24h_pct", 0.0) or 0.0)


def _oi_label(pct: float, oi_change: float) -> str:
    if pct > 0 and oi_change > 0:
        return "LONG BUILD-UP"
    if pct < 0 and oi_change > 0:
        return "SHORT BUILD-UP"
    if pct > 0 and oi_change < 0:
        return "SHORT COVERING"
    if pct < 0 and oi_change < 0:
        return "LONG UNWINDING"
    return "NEUTRAL"


def _conv_proxy(state, pct: float) -> int:
    """Soft 0–100 conviction stand-in until ob-quant-core ships."""
    atr = float(getattr(state, "atr_14", 0) or 0)
    price = float(getattr(state, "current_price", 0) or 0)
    atr_pct = (atr / price * 100.0) if price > 0 and atr > 0 else 0.35
    strength = abs(pct) / max(atr_pct, 0.05)
    rsi = float(getattr(state, "rsi_14", 50) or 50)
    rsi_boost = 0.0
    if pct >= 0 and rsi >= 55:
        rsi_boost = min(12.0, (rsi - 50) * 0.6)
    elif pct < 0 and rsi <= 45:
        rsi_boost = min(12.0, (50 - rsi) * 0.6)
    oi = abs(float(getattr(state, "oi_change_1h_pct", 0) or 0))
    cvd = str(getattr(state, "cvd_trend", "neutral") or "neutral")
    cvd_boost = 8.0 if ("bullish" in cvd and pct >= 0) or ("bearish" in cvd and pct < 0) else 0.0
    raw = 42.0 + min(38.0, strength * 14.0) + rsi_boost + min(10.0, oi * 0.8) + cvd_boost
    return int(max(1, min(99, round(raw))))


def _sparkline(state, n: int = 45) -> list[float]:
    candles = getattr(state, "candles_5m", None) or getattr(state, "candles_1m", None) or []
    closes = [float(c.close) for c in candles[-n:] if getattr(c, "close", 0)]
    if len(closes) < 2:
        return []
    lo, hi = min(closes), max(closes)
    span = hi - lo if hi > lo else 1.0
    return [round((c - lo) / span, 4) for c in closes]


def _trajectory(state, pct: float, steps: int = 60) -> list[float]:
    """Normalize recent closes into a session-style % path ending at pct."""
    candles = getattr(state, "candles_1m", None) or getattr(state, "candles_5m", None) or []
    if len(candles) < 4:
        return []
    sample = candles[-steps:]
    base = float(sample[0].open or sample[0].close or 0)
    if base <= 0:
        return []
    pts = [((float(c.close) - base) / base) * 100.0 for c in sample]
    if pts:
        pts[-1] = pct
    return [round(p, 4) for p in pts]


def instrument_from_state(state, *, rank: int, side: str) -> dict:
    sym = str(getattr(state, "symbol", "")).upper()
    if not sym.endswith("USDT") and sym.endswith("USD"):
        sym = sym + "T"  # BTCUSD (Delta) → keep display as BTCUSDT-style when already USDT
    display = sym if sym.endswith("USDT") else f"{getattr(state, 'base_asset', sym).upper()}USDT"
    pct = round(_session_pct(state), 2)
    price = float(getattr(state, "current_price", 0) or 0)
    oi_chg = float(getattr(state, "oi_change_1h_pct", 0) or 0)
    atr = float(getattr(state, "atr_14", 0) or 0)
    atr_pct = round((atr / price * 100.0), 4) if price > 0 and atr > 0 else None
    funding = getattr(state, "funding_rate_per_8h", None)
    narrative = NARRATIVE_BY_SYMBOL.get(display, NARRATIVE_BY_SYMBOL.get(sym, "OTHER"))
    tick_ms = int(getattr(state, "last_tick_ms", 0) or 0)
    source = "delta" if tick_ms > 0 else "store"
    return {
        "sym": display,
        "badge": _badge(display),
        "narrative": narrative,
        "side": side,
        "rank": rank,
        "price": price,
        "pct": pct,
        "conv": _conv_proxy(state, pct),
        "oi_change_1h_pct": round(oi_chg, 2),
        "oi_label": _oi_label(pct, oi_chg),
        "cvd_trend": str(getattr(state, "cvd_trend", "neutral") or "neutral"),
        "rsi_14": round(float(getattr(state, "rsi_14", 50) or 50), 2),
        "atr_pct": atr_pct,
        "funding_rate_pct": None if funding is None else round(float(funding) * 100.0, 4),
        "volume_24h": float(getattr(state, "volume_24h", 0) or 0),
        "high_24h": float(getattr(state, "high_24h", 0) or 0),
        "low_24h": float(getattr(state, "low_24h", 0) or 0),
        "sentiment_score": float(getattr(state, "sentiment_score", 0) or 0),
        "source": source,
        "sparkline": _sparkline(state),
        "trajectory": _trajectory(state, pct),
    }


def build_flow_payload(states: list, *, meta: dict | None = None) -> dict:
    """Pure builder: CryptoState list → Order-Block flow snapshot."""
    priced = [s for s in states if float(getattr(s, "current_price", 0) or 0) > 0]
    scored = []
    for s in priced:
        pct = _session_pct(s)
        scored.append((pct, s))

    bulls = sorted([(p, s) for p, s in scored if p > 0], key=lambda x: -x[0])
    bears = sorted([(p, s) for p, s in scored if p < 0], key=lambda x: x[0])
    flats = [(p, s) for p, s in scored if p == 0]

    # Flats sit below the cut on the bull side for spine density.
    instruments: list[dict] = []
    for i, (pct, s) in enumerate(bulls, start=1):
        instruments.append(instrument_from_state(s, rank=i, side="bull"))
    for i, (pct, s) in enumerate(flats, start=len(bulls) + 1):
        instruments.append(instrument_from_state(s, rank=i, side="bull"))
    for i, (pct, s) in enumerate(bears, start=1):
        instruments.append(instrument_from_state(s, rank=i, side="bear"))

    # Narrative aggregates from live instruments.
    buckets: dict[str, list[float]] = {}
    for inst in instruments:
        buckets.setdefault(inst["narrative"], []).append(float(inst["pct"]))
    narratives = []
    for name, pcts in buckets.items():
        avg = sum(pcts) / len(pcts)
        bull_n = sum(1 for p in pcts if p >= 0)
        narratives.append({
            "name": name,
            "pct": round(avg, 2),
            "bull_ratio": round(bull_n / max(1, len(pcts)), 2),
            "side": "bull" if avg >= 0 else "bear",
            "count": len(pcts),
        })
    narratives.sort(key=lambda n: -n["pct"])

    leading = narratives[0] if narratives else None
    lagging = narratives[-1] if narratives else None

    return {
        "market": "CRYPTO",
        "primary_venue": "delta",
        "secondary_venue": "binance",
        "currency": "$",
        "timezone": "UTC",
        "ts": datetime.now(UTC).isoformat(),
        "instrument_count": len(instruments),
        "breadth": {
            "bullish": len(bulls),
            "bearish": len(bears),
            "flat": len(flats),
        },
        "leading_narrative": leading,
        "lagging_narrative": lagging,
        "narratives": narratives,
        "instruments": instruments,
        "cry002": meta or {},
    }


def _cry002_meta() -> dict:
    from config.settings import settings
    mode = (settings.delta_india_mode or "off").lower()
    live_orders = bool(settings.delta_india_live_orders)
    return {
        "delta_mode": mode,
        "delta_live": mode == "live" and live_orders,
        "delta_live_orders": live_orders,
        "paper_trading_enabled": bool(settings.paper_trading_enabled),
        "delta_only_mode": bool(getattr(settings, "delta_only_mode", False)),
        "kill_switch": bool(settings.delta_india_kill_switch),
    }


async def serve_ob_index(_request: web.Request) -> web.Response:
    if not _INDEX.is_file():
        return web.Response(
            text="Order-Block terminal UI missing (ob-terminal-ui/index.html).",
            status=503,
            content_type="text/plain",
        )
    return web.FileResponse(_INDEX)


async def serve_ob_v2(_request: web.Request) -> web.Response:
    if not _INDEX_V2.is_file():
        return web.Response(
            text="Order-Block terminal v2 UI missing (ob-terminal-ui/v2.html).",
            status=503,
            content_type="text/plain",
        )
    return web.FileResponse(_INDEX_V2)


def register(app: web.Application, runner) -> None:
    async def api_ob_flow(_request: web.Request) -> web.Response:
        store = getattr(runner, "crypto_store", None)
        states = await store.get_all() if store is not None else []
        payload = build_flow_payload(list(states), meta=_cry002_meta())
        return web.Response(
            text=json.dumps(payload, default=str),
            content_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    async def api_ob_meta(_request: web.Request) -> web.Response:
        count = 0
        delta_ws = None
        store = getattr(runner, "crypto_store", None)
        if store is not None:
            count = len(await store.get_all())
        status = getattr(runner, "get_status", None)
        if callable(status):
            try:
                blob = status()
                delta_ws = (blob.get("crypto") or {}).get("delta_ws") if isinstance(blob, dict) else None
            except Exception:
                delta_ws = None
        return web.Response(
            text=json.dumps({
                "primary_venue": "delta",
                "secondary_venue": "binance",
                "ui": "/ob",
                "ui_classic": "/ob",
                "ui_v2": "/ob/v2",
                "flow": "/api/ob/flow",
                "watchlist_size": count,
                "delta_ws": delta_ws,
                "cry002": _cry002_meta(),
                "server_time": datetime.now(UTC).isoformat(),
            }, default=str),
            content_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    app.router.add_get("/ob", serve_ob_index)
    app.router.add_get("/ob/", serve_ob_index)
    app.router.add_get("/ob/v2", serve_ob_v2)
    app.router.add_get("/ob/v2/", serve_ob_v2)
    app.router.add_get("/api/ob/flow", api_ob_flow)
    app.router.add_get("/api/ob/meta", api_ob_meta)
