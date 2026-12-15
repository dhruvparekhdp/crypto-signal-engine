"""
APScheduler-based 24/7 job runner.

Market data, in order of trust:
  - Binance klines (60s)  → real 1-minute OHLCV plus depth; everything derives from it
  - CoinDCX ticker (30s)  → keeps price fresh between kline polls
  - CoinGecko (60s)       → covers anything CoinDCX does not list

Jobs:
  - binance_klines / coindcx_poll / coingecko_poll → market data
  - binance_oi_poll (120s)      → futures open interest, for leverage build-up
  - crypto_analysis (60s)       → run the detectors, alert, queue for paper trading
  - crypto_news / sentiment     → CryptoPanic headlines, Fear & Greed
  - paper_trading_tick (30s)    → resolve open positions, then consider new ones
  - resolve_signal_outcomes     → score fired signals against what price did next
  - crypto_snapshot / db_cleanup / heartbeat

Candles are never persisted — they live in memory, capped per symbol, and are
refetched on boot. Only fired signals, snapshots and paper trades reach the DB.
"""
import asyncio
import html
import json
import math
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telegram.constants import ParseMode

from analysis import binance_filters as bfilters
from analysis import swing_book as sb_mod
from analysis.crypto_engine import CryptoEngine
from analysis.crypto_signal import CryptoSignal, make_mirror_signal
from analysis.crypto_state_store import CommodityStateStore, CryptoStateStore
from analysis.mirror_review import (
    TrackedCandidate,
    TrackedPair,
    breach_reason,
    elapsed_pct,
    local_confidence_estimate,
)
from analysis.multi_horizon_predictor import MultiHorizonPredictor
from analysis.paper_cycle import (
    ClosedTradeView,
    CycleState,
    config_for_cycle,
    cycle_outcome,
    now_utc,
    open_from_signal,
    resolve_at_price,
    should_open,
    summarise,
)
from analysis.paper_trading import Position, Side
from analysis.sentiment import SentimentAnalyzer
from collectors.binance_futures_oi import BinanceFuturesOICollector
from collectors.binance_klines import BinanceKlines
from collectors.binance_ws import BinanceWSCollector
from collectors.coindcx import CoinDCXCollector
from collectors.coingecko import CoinGeckoCollector
from collectors.delta_market import DeltaMarket
from collectors.cryptopanic import CryptoPanicCollector
from collectors.llm_client import should_call_again
from collectors.macro_sentinel import GroqSentinel
from collectors.sentiment_feeds import adjust_confidence, fetch_fear_greed
from collectors.twelvedata_ws import TwelveDataWSCollector
from config.settings import settings
from notifications.crypto_formatter import (
    format_crypto_signal,
    format_cycle_end,
    format_paper_trade,
)
from notifications.telegram_notifier import TelegramNotifier
from storage.database import AsyncSessionFactory
from storage.repository import Repository

log = structlog.get_logger()


def _binance_only() -> bool:
    """Binance-only data mode, unless Delta-only is on (18 Oct 2026: production had both saved; the stale Binance-only
    flag kept the Fear & Greed and news jobs off while every price already came from Delta)."""
    return bool(settings.binance_only_mode) and not bool(getattr(settings, "delta_only_mode", False))


def open_risk_frac(p) -> float:
    """Share of entry price still at risk to the stop. A stop locked beyond entry (profit locked) risks nothing - the
    side-risk cap used abs(entry - stop) and counted locked profit as risk (18 Oct 2026: it blocked SUI, the first
    signal after live started, with 5 shorts open of which 2 were locked)."""
    side = 1 if getattr(p.side, "value", p.side) == "long" else -1
    return max(0.0, side * (p.entry_price - p.stop_price) / p.entry_price) if p.entry_price > 0 else 0.0


def delta_rows_for_store(bars: list[dict], symbol: str, interval: str, now: datetime) -> list[dict]:
    """Delta candles (collectors.delta_market shape) -> market_candles rows: closed bars only, bad prices dropped."""
    step = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}[interval]
    out = []
    for b in bars:
        t = b["timestamp"]
        o, h, lo, c = b["open"], b["high"], b["low"], b["close"]
        if min(o, h, lo, c) <= 0 or h < lo or (t + timedelta(seconds=step)) > now:
            continue
        out.append({"symbol": symbol.lower(), "interval": interval, "open_time": t.replace(tzinfo=None),
                    "open": o, "high": h, "low": lo, "close": c, "volume": b.get("volume", 0.0),
                    "quote_volume": 0.0, "trades": 0, "taker_buy_volume": 0.0, "source": "delta"})
    return out


def _trade_snapshot(pos) -> dict:
    return {"stop": pos.stop_price, "target": pos.target_price, "trail": pos.trail_active,
            "trail_r": pos.trail_r_override, "lock": pos.locked_roe}


def _event(pos, cycle_id: int, now: datetime, kind: str, field: str = "", old: str = "",
           new: str = "", note: str = "") -> dict:
    return {"cycle_id": cycle_id, "symbol": pos.symbol.lower(),
            "opened_at": pos.opened_at.replace(tzinfo=None) if pos.opened_at.tzinfo
            else pos.opened_at,
            "at": now.replace(tzinfo=None) if now.tzinfo else now,
            "kind": kind, "field": field, "old": old, "new": new, "note": note}


def _trade_changes(before: dict, pos, cycle_id: int, now: datetime, price: float) -> list[dict]:
    """
    What moved on this tick, as log rows. A trailing stop moves a little on
    most ticks, so a stop move is logged only when it is at least 0.02% of
    price (or it is the trail's first move): the log should read like a
    trader's notes, not a tick stream.
    """
    out = []
    ref = price or pos.entry_price
    if before["trail"] != pos.trail_active and pos.trail_active:
        out.append(_event(pos, cycle_id, now, "trail", "trail", "off", "on",
                          f"trail armed at price {price:.6g}"))
    if before["stop"] != pos.stop_price and (
            abs(pos.stop_price - before["stop"]) / ref >= 0.0002
            or (pos.trail_active and not before["trail"])):
        side = 1 if str(getattr(pos.side, "value", pos.side)) == "long" else -1
        locked = side * (pos.stop_price - pos.entry_price) / pos.entry_price * 100
        was = side * (before["stop"] - pos.entry_price) / pos.entry_price * 100
        kind = "lock" if was <= 0 < locked else "stop"
        note = (f"profit locked: stop {locked:+.2f}% beyond entry at price {price:.6g}"
                if kind == "lock" else f"price {price:.6g} · stop now {locked:+.2f}% from entry")
        out.append(_event(pos, cycle_id, now, kind, "stop", f"{before['stop']:.6g}",
                          f"{pos.stop_price:.6g}", note))
    if before["target"] != pos.target_price:
        released = not pos.target_price or not math.isfinite(pos.target_price)
        out.append(_event(pos, cycle_id, now, "target", "target", f"{before['target']:.6g}",
                          "released" if released else f"{pos.target_price:.6g}",
                          "target released: the trail decides the exit" if released else ""))
    if before["trail_r"] != pos.trail_r_override and pos.trail_r_override is not None:
        old = f"{before['trail_r']:.2f}R" if before["trail_r"] is not None else "default"
        out.append(_event(pos, cycle_id, now, "trail", "trail distance", old,
                          f"{pos.trail_r_override:.2f}R", "set by the AI confidence"))
    return out


def _code_version() -> tuple[str, str]:
    """(short commit, subject) of the running code, or ('unknown', '')."""
    import html
    import subprocess
    try:
        out = subprocess.run(
            ["git", "-C", str(Path(__file__).resolve().parent.parent), "log", "-1",
             "--format=%h%x09%s"], capture_output=True, text=True, timeout=5).stdout.strip()
        sha, _, subject = out.partition("\t")
        return (sha or "unknown"), html.escape(subject[:120])
    except Exception:
        return "unknown", ""


def _version_changed(path: Path, sha: str) -> bool:
    """True when this start runs different code from the last one (a deploy)."""
    try:
        previous = path.read_text().strip() if path.exists() else ""
    except OSError:
        previous = ""
    if sha == "unknown" or sha == previous:
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(sha)
    except OSError:
        pass
    return True


def _record_start(path: Path, window_minutes: int = 60) -> list[str]:
    """Append this start to the file; return the starts within the window, this one included."""
    import json
    now = datetime.now(UTC)
    try:
        starts = json.loads(path.read_text()) if path.exists() else []
    except (OSError, ValueError):
        starts = []
    recent = [t for t in starts
              if (now - datetime.fromisoformat(t)).total_seconds() < window_minutes * 60]
    recent.append(now.isoformat())
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(recent))
    except OSError:
        pass
    return recent




def _briefing_can_wait(latest, now, event_near: bool) -> bool:
    """Skip the web-searched briefing while nothing is happening: the last briefing found no events, it is
    younger than market_briefing_quiet_minutes, and no scheduled event is near. 17% of briefings were the
    same "no new events" line, each one a Groq call out of the shared free-tier quota."""
    if latest is None or event_near:
        return False
    try:
        events = json.loads(latest.events or "[]")
    except (TypeError, ValueError):
        events = []
    if events:
        return False
    created = latest.created_at if latest.created_at.tzinfo else latest.created_at.replace(tzinfo=UTC)
    return (now - created).total_seconds() < settings.market_briefing_quiet_minutes * 60

def _tf_minutes(tf: str) -> float:
    """'16m' -> 16, '1h' -> 60, '4h' -> 240, '1d' -> 1440; unknown -> 0 (never passes a minimum)."""
    t = str(tf or "").strip().lower()
    try:
        if t.endswith("m"):
            return float(t[:-1])
        if t.endswith("h"):
            return float(t[:-1]) * 60
        if t.endswith("d"):
            return float(t[:-1]) * 1440
    except ValueError:
        pass
    return 0.0

def _signal_alert_due(sig) -> bool:
    """Telegram a signal only when it can become a trade. Shadow families (intraday since the owner switched it off,
    14-15 Oct 2026) stay logged and on the portal, but alerting them read as 'many signals, none traded' (18 Oct: 167
    intraday alerts vs 5 swing signals since live started). shadow_signal_alerts=True brings them back."""
    if not settings.crypto_alert_telegram:
        return False
    return _family_may_trade(sig) or bool(getattr(settings, "shadow_signal_alerts", False))


def _family_may_trade(sig) -> bool:
    """Only the families named in settings.paper_open_families open paper trades; the rest are shadow
    signals, logged for comparison. 'swing' covers swing_* signals, 'intraday' everything else."""
    allowed = {f.strip() for f in (settings.paper_open_families or "").split(",") if f.strip()}
    swing = str(getattr(sig, "signal_type", "")).startswith("swing_")
    if not swing and "intraday" in allowed:
        # owner 14 Oct 2026: intraday trades only on strong confidence and on signals of 1 hour or longer
        # (backtests: 15m strategies lose after costs)
        return (float(getattr(sig, "confidence", 0.0) or 0.0) >= settings.intraday_min_confidence
                and _tf_minutes(getattr(sig, "timeframe", "")) >= settings.intraday_min_timeframe_minutes)
    if "all" in allowed:
        return True
    return ("swing" if swing else "intraday") in allowed

# Live order refusals worth a Telegram message; routine skips (too small, book full, already open) stay quiet.
_QUIET_LIVE_REASONS = ("below_one_contract", "delta_book_full", "already_open_on_delta", "stop_too_close",
                       "stop_too_wide_for_leverage", "no_delta_product", "kill_switch", "mode_off")


def live_order_alert(plan, risk_pct: float) -> str:
    """Telegram text for a real-money Delta order: placed (with its stop, target and Rs risk) or refused for a reason
    the owner should know about. '' when there is nothing worth sending (owner, 18 Oct 2026)."""
    coin = (getattr(plan, "delta_symbol", "") or "").removesuffix("USD") or "?"
    if getattr(plan, "ok", False):
        side = "LONG 🟢" if getattr(plan, "side", "") == "buy" else "SHORT 🔴"
        return (f"💰 <b>LIVE ₹ ORDER · Delta India</b>\n<b>{coin}</b> · {side} · {plan.size} contracts · "
                f"{getattr(plan, 'leverage', 0)}x\nEntry ~{getattr(plan, 'entry', 0):,.6g} · Stop <b>{getattr(plan, 'stop', 0):,.6g}</b> · "
                f"Target {getattr(plan, 'target', 0):,.6g}\nRisk ₹{getattr(plan, 'risk_inr', 0):,.0f} of ₹{getattr(plan, 'inr_available', 0):,.0f} "
                f"({risk_pct * 100:g}% rule) · stop and target are on Delta\nBook → Live ₹ for the live view")
    reason = str(getattr(plan, "reason", "") or "")
    if not reason or reason.startswith(_QUIET_LIVE_REASONS):
        return ""
    return (f"⚠️ <b>LIVE ₹ order NOT placed · {coin}</b>\nReason: {reason[:160]}\n"
            "Paper and the demo still take the trade. Book → Live ₹ shows the order log.")


class AppRunner:
    def __init__(self) -> None:
        self.notifier = TelegramNotifier()
        self.scheduler = AsyncIOScheduler()
        # Crypto & Commodities — watchlist itself is DB-backed, loaded in start()
        self.crypto_store = CryptoStateStore()
        self.commodity_store = CommodityStateStore()
        self.coindcx = CoinDCXCollector(self.crypto_store)
        self.coingecko = CoinGeckoCollector(self.crypto_store)
        self.binance_ws = BinanceWSCollector(self.crypto_store)
        self.klines = BinanceKlines(self.crypto_store)
        self.delta_market = DeltaMarket(self.crypto_store)
        from collectors.delta_ws import DeltaWSCollector
        from collectors.market_intel import MarketIntelCollector
        self.delta_ws = DeltaWSCollector(self.crypto_store)        # real-time Delta prices (18 Oct 2026)
        self.twelvedata_ws = TwelveDataWSCollector(self.commodity_store)
        self.cryptopanic = CryptoPanicCollector()
        self.sentiment = SentimentAnalyzer()
        self.crypto_engine = CryptoEngine()
        self.groq_sentinel = GroqSentinel()
        # The last research pass, kept in memory so /api/research can serve it
        # without recomputing. It survives until restart, which is the right
        # lifetime for something regenerated weekly.
        self.last_research: dict = {}
        self.last_research_text: str = ""
        # When each symbol's open position was last put to the reviewer. The
        # tick is every 30s and no market reconsiders that often.
        self._last_position_review: dict[str, datetime] = {}
        # Why the last event-monitor call fell through its chain, for /moves.
        self._monitor_failures: list[str] = []
        self._v2_bt_state: dict = {}
        # symbol -> time of an unconfirmed model "close" vote.
        self._close_votes: dict[str, datetime] = {}
        self._tick_notes: list[str] = []
        # Groq's bull/bear read per news or calendar event (event_bias.py).
        self._event_biases: dict[str, dict] = {}
        self._event_bias_pending: set[str] = set()
        self.oi_collector = BinanceFuturesOICollector(self.crypto_store)
        self._pending_paper_signals: list[tuple[CryptoSignal, object]] = []
        self._pending_swing: list[CryptoSignal] = []
        self._retest_orders: dict = {}
        self._pyramided_keys: set[str] = set()
        from analysis.grid_sleeve import BoundedGridManager
        self.grid_sleeve = BoundedGridManager()
        self._swing_seen: dict[str, int] = {}
        self._swing_last: dict[str, dict] = {}
        self._regime_daily: dict[str, tuple] = {}     # symbol -> (UTC day, Bars of closed daily bars)
        self._regime_now: dict = {}
        self._swing_scan_last_ok: float | None = None
        self._swing_scan_errors: int = 0
        self._paper_tick_last_ok: float | None = None
        self._paper_tick_errors: int = 0
        self._watchdog_last_alert_at: float = 0.0
        self._watchdog_was_stuck: bool = False
        self.market_intel = MarketIntelCollector()
        # Mirror review (27 Sep): primary+mirror candidate pairs held between
        # AI reviews while settings.mirror_review_enabled is on, keyed by
        # the primary candidate's round-0 crypto_signal_log id. Empty and
        # untouched when the feature is off.
        self._tracked_signal_pairs: dict[int, TrackedPair] = {}
        self.fear_greed = None
        # High-impact headlines seen by the news job, as blackout events.
        self._news_events: tuple = ()
        # Latest web-searched world briefing (a MarketBriefing row).
        self.latest_briefing = None
        # Event monitor bookkeeping: calls today (for the free-tier cap) and
        # when it last ran (so a fast-move trigger cannot fire it twice).
        self._monitor_day = None
        self._monitor_calls = 0
        self._monitor_release_calls = 0
        self._monitor_last_run = None
        self.multi_horizon = MultiHorizonPredictor()
        self._ws_tasks: list[asyncio.Task] = []
        # Binance-only leaves klines as the single source of candles, depth
        # and price, so the three of them cannot disagree with each other.
        self.collector_enabled: dict[str, bool] = {}
        self._binance_ws_task: asyncio.Task | None = None
        # Consecutive LLM-chain failure counter per role — used to throttle
        # Telegram alerts (fire on 1st failure, then every 3rd).
        self._llm_fail_counts: dict[str, int] = {}
        self.sync_collectors()
        # Feed health may notify through the existing Telegram bot. The flag
        # defaults off, so installing the hook sends nothing until it is set.
        from collectors.source_health import get_registry
        get_registry().set_hook(self._notify_source_health)


    async def _notify_source_health(self, feed: str, status: str, detail: dict) -> None:
        """Tell the owner a data source changed state. Off unless the flag is set.

        Uses the existing Telegram notifier. It never places or changes an order.
        """
        if not getattr(settings, "source_health_notify_enabled", False):
            return
        when = detail.get("last_success_at") or "never"
        text = (f"Data source {feed} is {status}. "
                f"errors={detail.get('error_count', 0)} "
                f"latency_ms={detail.get('last_latency_ms')} "
                f"last_success={when}")
        err = str(detail.get("last_error") or "").strip()
        if err:
            text += f"\n{err[:160]}"
        await self.notifier.send_text(text)

    def sync_collectors(self) -> None:
        """Collector switches from settings. Delta-only / Binance-only force others off."""
        delta_only = bool(getattr(settings, "delta_only_mode", False))
        only = settings.binance_only_mode and not delta_only
        self.collector_enabled.update({
            "delta": (settings.delta_india_data_enabled or delta_only) and True,
            "coindcx": settings.coindcx_enabled and not only and not delta_only,
            "coingecko": settings.coingecko_enabled and not only and not delta_only,
            "binance_ws": settings.binance_ws_enabled and not delta_only,
            "binance_klines": settings.binance_klines_enabled and not delta_only,
            "twelvedata_ws": settings.twelvedata_enabled and not only and not delta_only,
        })

    def _sync_binance_ws(self) -> None:
        """Start or stop the Binance stream now, not at the next restart."""
        running = self._binance_ws_task is not None and not self._binance_ws_task.done()
        if self.collector_enabled.get("binance_ws") and not running:
            self._binance_ws_task = asyncio.create_task(self.binance_ws.run_forever(),
                                                        name="binance_ws")
            self._ws_tasks.append(self._binance_ws_task)
            log.info("binance_ws_task_spawned")
        elif not self.collector_enabled.get("binance_ws") and running:
            self._binance_ws_task.cancel()
            log.info("binance_ws_task_stopped")

    async def _alert_llm_outage(self, role: str, failures: list[str]) -> None:
        """Send a Telegram alert when ALL LLM providers fail for a role.

        Alerts on the 1st consecutive failure, then at most once every 6 hours per role: the old "every 3rd"
        rule sent 14 alerts in a day while Groq's daily quota was spent.
        """
        count = self._llm_fail_counts.get(role, 0) + 1
        self._llm_fail_counts[role] = count
        from collectors.llm_budget import budget
        if budget().alert_due(role):                      # once per 6 h per role, remembered across restarts
            short = "\n".join(f"• {f[:120]}" for f in failures[:4])
            msg = (f"🔴 <b>ALL LLM providers failed</b> for <code>{role}</code> "
                   f"({count}x in a row)\n\n{short}\n\n"
                   f"No {role} will be generated until a provider recovers.")
            await self.notifier.send_text(msg, parse_mode=ParseMode.HTML)
            log.warning("llm_outage_alert_sent", role=role, consecutive=count)

    def _reset_llm_fail(self, role: str) -> None:
        """Clear the failure counter when a role succeeds."""
        self._llm_fail_counts.pop(role, None)

    async def load_settings_overrides(self) -> list[str]:
        """Apply the settings saved on /settings (database beats .env)."""
        from config.overrides import apply
        try:
            async with AsyncSessionFactory() as session:
                stored = await Repository(session).get_app_settings()
        except Exception:
            log.exception("settings_overrides_load_failed")
            return []
        applied = apply(settings, stored)
        await self._encrypt_stored_secrets(stored)
        self.sync_collectors()
        log.info("settings_overrides_applied", keys=applied)
        return applied

    async def _encrypt_stored_secrets(self, stored: dict) -> None:
        """Keys saved before encryption existed are re-saved encrypted, once, at start-up."""
        from config import secret_box
        from config.overrides import BY_KEY
        if not secret_box.available():
            return
        plain = {k: v for k, v in stored.items()
                 if k in BY_KEY and BY_KEY[k].kind == "secret" and isinstance(v, str) and v}
        if not plain:
            return
        try:
            async with AsyncSessionFactory() as session:
                await Repository(session).save_app_settings({k: secret_box.seal(v) for k, v in plain.items()})
            log.info("stored_secrets_encrypted", keys=sorted(plain))
        except Exception:
            log.exception("stored_secrets_encrypt_failed")

    def on_settings_changed(self, keys: list[str]) -> None:
        """React to a save on /settings without a restart where possible."""
        self.sync_collectors()
        self._sync_binance_ws()
        log.info("settings_changed", keys=keys)

    async def _coindcx_job(self) -> None:
        if not self.collector_enabled.get("coindcx", True):
            return
        try:
            await self.coindcx.fetch()
        except Exception:
            log.exception("coindcx_job_failed")

    async def _klines_job(self) -> None:
        """
        Pull real 1-minute bars, replacing the poll-aggregated ones.

        Venue: Delta India when delta_only_mode (or delta data) is on; else Binance.
        """
        self.sync_collectors()
        if self.collector_enabled.get("delta") and (
                settings.delta_only_mode or settings.delta_india_data_enabled):
            try:
                await self.delta_market.fetch()
            except Exception:
                log.exception("delta_klines_job_failed")
            if settings.delta_only_mode:
                # Delta is the source (live money is on Delta). Any coin Delta could not serve this round gets its
                # candles from Binance, so prices never go blank (17 Oct 2026: Delta candles answered 502 for every
                # coin; after a restart every price read 0.0).
                await self._binance_fallback_candles()
                return
        if not self.collector_enabled.get("binance_klines", settings.binance_klines_enabled):
            return
        try:
            await self.klines.fetch()
        except Exception:
            log.exception("klines_job_failed")

    async def _binance_fallback_candles(self) -> None:
        try:
            symbols = await self.crypto_store.get_symbols()
        except Exception:  # noqa: BLE001
            return
        missing = [s for s in symbols if s not in self.delta_market.refreshed]
        if not missing:
            return
        filled = []
        for sym in missing:
            try:
                bars = await self.klines.fetch_candles(sym)
                if bars and len(bars) >= 20:
                    await self.crypto_store.replace_candles(sym, bars)
                    filled.append(sym)
            except Exception as e:  # noqa: BLE001
                log.debug("binance_fallback_candles_failed", symbol=sym, error=str(e)[:120])
        log.warning("delta_candles_binance_fallback", missing=len(missing), filled=len(filled),
                    delta_error=self.delta_market.last_error[:80])

    async def _coingecko_job(self) -> None:
        if not self.collector_enabled.get("coingecko", True):
            return
        try:
            await self.coingecko.fetch()
        except Exception:
            log.exception("coingecko_job_failed")


    # ── Paper trading simulator ───────────────────────────────────────────

    async def _refresh_sentiment_job(self) -> None:
        """Fetch the Fear & Greed index. Cached, because it only moves daily."""
        if not settings.sentiment_feeds_enabled:
            return
        try:
            self.fear_greed = await fetch_fear_greed()
            if self.fear_greed:
                log.info("fear_greed", value=self.fear_greed.value,
                         classification=self.fear_greed.classification)
        except Exception:
            log.exception("fear_greed_job_failed")

    async def _ensure_cycle(self, repo) -> object | None:
        """Return the running cycle, starting one if none exists."""
        # Retire any duplicate first, so a second cycle created by a second
        # worker cannot quietly take ownership of the next trade.
        closed = await repo.close_duplicate_cycles()
        if closed:
            log.error("duplicate_paper_cycles_closed", closed=closed,
                      hint="more than one worker was running the paper job")
        cycle = await repo.get_running_cycle()
        if cycle is not None:
            return cycle
        pcfg = await repo.get_paper_config()
        cycle = await repo.start_cycle(
            starting_wallet=pcfg.starting_wallet,
            target_wallet=pcfg.target_wallet,
            leverage=(pcfg.max_leverage if pcfg.scaled_leverage
                      else pcfg.leverage),
            stop_pct_of_margin=pcfg.stop_pct_of_margin,
            reward_risk=pcfg.reward_risk,
            min_confidence=pcfg.min_confidence,
            trailing_enabled=pcfg.trailing_enabled,
            scaled_sizing=pcfg.scaled_sizing,
            scaled_leverage=pcfg.scaled_leverage,
            ladder_enabled=pcfg.ladder_enabled,
            ladder_tight=pcfg.ladder_tight,
            sizing_floor_pct=pcfg.sizing_floor_pct,
            sizing_ceiling_pct=pcfg.sizing_ceiling_pct,
        )
        log.info("paper_cycle_started", cycle_id=cycle.id,
                 wallet=cycle.starting_wallet, leverage=cycle.leverage)
        return cycle

    def _restore_position(self, row) -> Position:
        """Rebuild an in-memory Position from its database row."""
        pos = Position(
            symbol=row.symbol,
            side=Side.LONG if row.side == "long" else Side.SHORT,
            entry_price=row.entry_price,
            margin=row.margin,
            leverage=row.leverage,
            stop_price=row.stop_price,
            target_price=row.target_price,
            liq_price=row.liq_price,
            opened_at=row.opened_at.replace(tzinfo=UTC),
            entry_fee=row.entry_fee,
            signal_type=row.signal_type,
            timeframe=row.timeframe,
            confidence=row.confidence,
            expires_at=(row.expires_at.replace(tzinfo=UTC)
                        if row.expires_at else None),
            usdt_inr=row.usdt_inr,
            signal_price=row.signal_price,
            initial_stop_price=row.initial_stop_price,
            peak_price=row.peak_price,
            trail_active=row.trail_active,
        )
        pos.trail_r_override = getattr(row, "trail_r_override", None)
        pos.locked_roe = getattr(row, "locked_roe", None)
        pos.stop_moved_by_profit_lock = getattr(row, "stop_moved_by_profit_lock", False)
        pos.trade_mode = getattr(row, "trade_mode", "intraday")
        pos.strategy_version = getattr(row, "strategy_version", "") or ""
        pos.tp1_price = getattr(row, "tp1_price", 0.0)
        pos.tp2_price = getattr(row, "tp2_price", 0.0)
        pos.partial_closed = getattr(row, "partial_closed", False)
        pos.partial_pnl = getattr(row, "partial_pnl", 0.0)
        # Size was fixed at fill time, so it is restored rather than re-derived:
        # recomputing it from the current wallet would silently resize the
        # position every time the process restarts.
        pos._coin_qty = row.coin_qty
        return pos

    async def _paper_trading_job(self) -> None:
        """
        One tick of the live paper-trading cycle.

        Resolves open positions against current prices first, then considers
        new ones — so a position can never be opened and closed on the same
        tick using the same information.
        """
        try:
            async with AsyncSessionFactory() as session:
                repo = Repository(session)
                pcfg = await repo.get_paper_config()
                if not pcfg.enabled:
                    return
                cycle = await self._ensure_cycle(repo)
                if cycle is None:
                    return

                # live=pcfg: every risk/behaviour knob (confidence floor,
                # leverage, stop size, sizing, trailing, ladder...) comes
                # from the current Settings-page config, not the 16 Sep
                # snapshot the cycle started under — see config_for_cycle's
                # docstring. Only starting_wallet/target_wallet stay the
                # cycle's own.
                cfg = config_for_cycle(cycle, live=pcfg)
                wallet = cycle.wallet
                now = now_utc()

                rows = await repo.get_open_positions(cycle.id)
                states = {st.symbol: st for st in await self.crypto_store.get_all()}
                perp = (await self._perp_prices()
                        if settings.swing_perp_prices and (self._pending_swing or any(
                            getattr(r, "trade_mode", "") == "swing" for r in rows)) else {})

                # 1. Resolve what is already open.
                live: list[Position] = []
                live_ids: dict[int, int] = {}
                for row in rows:
                    pos = self._restore_position(row)
                    if settings.paper_real_funding:
                        pos.funding_override = await self._real_funding(row, now)
                    st = states.get(row.symbol)
                    current_price = st.current_price if (st and st.current_price > 0) else None
                    if getattr(row, "trade_mode", "") == "swing" and settings.swing_perp_prices:
                        pp = perp.get(row.symbol.upper())
                        if pp:
                            current_price = pp          # swing levels come from perp klines: judge them on the perp
                        else:
                            log.warning("swing_perp_price_missing", symbol=row.symbol, fallback="spot")
                    if current_price is None and hasattr(self, "commodity_store"):
                        # Fallback for commodities (e.g. xau/usd, gold)
                        for cs in await self.commodity_store.get_all():
                            if (cs.symbol.lower() == row.symbol.lower()
                                    or cs.symbol.replace("/", "").lower() == row.symbol.lower()
                                    or ("xau" in row.symbol.lower() and "xau" in cs.symbol.lower())):
                                if cs.current_price > 0:
                                    current_price = cs.current_price
                                    break

                    # If the position has timed out, force-close it even if price feed is missing
                    is_pos_expired = (
                        pos.is_expired(now)
                        if hasattr(pos, "is_expired")
                        else (
                            pos.expires_at is not None
                            and (
                                (now.replace(tzinfo=UTC) if now.tzinfo is None else now)
                                >= (pos.expires_at.replace(tzinfo=UTC) if pos.expires_at.tzinfo is None else pos.expires_at)
                            )
                        )
                    )
                    # the owner asked for this trade to be closed (needs a real price: never closed at a guess)
                    manual = (not is_pos_expired and bool(current_price) and current_price > 0
                              and self._manual_close_request(row) is not None)
                    if is_pos_expired or manual:
                        mark_price = current_price if (current_price and current_price > 0) else row.entry_price
                        from analysis.paper_cycle import fees_for
                        from analysis.paper_trading import ExitReason, close_position
                        trade = (close_position(pos, mark_price, ExitReason.MANUAL, now, fees_for(pos.symbol), wallet)
                                 if manual else resolve_at_price(pos, mark_price, now, cfg, wallet,
                                                                 lock=self._profit_lock()))
                        if trade is None:
                            trade = close_position(pos, mark_price, ExitReason.EXPIRY, now, fees_for(pos.symbol), wallet)
                        wallet = trade.wallet_after
                        await repo.close_position_atomic(cycle.id, row.id, trade, wallet)
                        if getattr(pos, "trade_mode", "") == "swing":
                            dres = await self._delta_call("on_paper_close", pos.symbol, trade.reason.value,
                                                          self._spec_of_pos(pos))
                            if not dres or dres.get("ok") or dres.get("reason") == "not_open_on_delta":
                                await self._channel_post("close", pos.symbol, trade.reason.value, trade.net_pnl > 0)
                        events = [_event(
                            pos, cycle.id, now, "closed", "exit", new=f"{trade.exit_price:.6g}",
                            note=(f"{trade.reason.value} · net ₹{trade.net_pnl:+.2f} "
                                  f"({trade.return_on_margin * 100:+.1f}% on margin) · "
                                  f"fees ₹{trade.fees_paid:.2f}"))]
                        await repo.add_trade_events(events)
                        if manual:
                            self._manual_close_done(row, trade)
                        log.info("paper_trade_manual_closed" if manual else "paper_trade_expired_closed",
                                 symbol=pos.symbol, reason=trade.reason.value, net=round(trade.net_pnl, 2),
                                 wallet=round(wallet, 2))
                        if settings.trade_notes_enabled and getattr(pos, "trade_mode", "") == "swing":
                            asyncio.create_task(self._close_trade_note(pos, row, trade, cycle.id, pcfg.alert_telegram))
                        if pcfg.alert_telegram:
                            await self.notifier.send_text(
                                format_paper_trade(trade, wallet), parse_mode=ParseMode.HTML)
                        continue

                    if current_price is None or current_price <= 0:
                        live_ids[len(live)] = row.id
                        live.append(pos)
                        continue

                    before = _trade_snapshot(pos)
                    self._tick_notes = []
                    swing = getattr(pos, "trade_mode", "") == "swing"   # tested exits only: stop, target, 7 days
                    # Dynamic Runner Extension:
                    # If trade reaches >= 1.8R, extend target dynamically into runner mode (+1.5R)
                    # and lock in at least +1.2R with trailing stop before resolve_at_price evaluates.
                    if not swing and current_price is not None and current_price > 0 and pos.extend_runner(current_price):
                        self._tick_notes.append(
                            f"Runner extension activated at {pos.r_multiple(current_price):.1f}R: "
                            f"target extended to {pos.target_price:.6g}, stop ratcheted to {pos.stop_price:.6g}"
                        )
                        log.info("paper_trade_runner_extended", symbol=pos.symbol,
                                 r=round(pos.r_multiple(current_price), 2),
                                 new_target=pos.target_price, new_stop=pos.stop_price)

                    if swing and settings.swing_partial_tp_r > 0 and not pos.partial_closed and current_price > 0:
                        if pos.r_multiple(current_price) >= settings.swing_partial_tp_r:
                            from analysis.paper_cycle import fees_for
                            prev_tp_stop = pos.stop_price
                            credit, p_net = pos.scale_out_tp1(
                                current_price, fees_for(pos.symbol), frac=settings.swing_partial_tp_frac
                            )
                            if credit > 0:
                                wallet += credit
                                self._tick_notes.append(
                                    f"partial TP ({int(settings.swing_partial_tp_frac * 100)}% at {pos.r_multiple(current_price):.2f}R): "
                                    f"net ₹{p_net:+.2f}, stop -> breakeven"
                                )
                                log.info("paper_trade_partial_tp", symbol=pos.symbol, net=round(p_net, 2),
                                         wallet=round(wallet, 2))
                                if pos.stop_price != prev_tp_stop:
                                    await self._delta_call("on_stop_change", pos.symbol, pos.stop_price,
                                                           self._spec_of_pos(pos), True)

                    if swing and settings.swing_breakeven_r > 0 and current_price > 0:
                        if pos.r_multiple(current_price) >= settings.swing_breakeven_r:
                            from analysis.paper_cycle import fees_for
                            prev_be_stop = pos.stop_price
                            if pos.move_to_breakeven(fees_for(pos.symbol)) and pos.stop_price != prev_be_stop:
                                self._tick_notes.append(
                                    f"auto-breakeven at {pos.r_multiple(current_price):.2f}R: "
                                    f"stop {prev_be_stop:.6g} -> {pos.stop_price:.6g}"
                                )
                                log.info("paper_trade_auto_breakeven", symbol=pos.symbol,
                                         r=round(pos.r_multiple(current_price), 2),
                                         new_stop=pos.stop_price)
                                await self._delta_call("on_stop_change", pos.symbol, pos.stop_price,
                                                       self._spec_of_pos(pos), True)

                    if swing and settings.swing_lock_mode != "off":
                        side_i = 1 if getattr(pos.side, "value", pos.side) == "long" else -1
                        if not pos.peak_price and (now - row.opened_at.replace(tzinfo=UTC)).total_seconds() > 600:
                            # opened before peaks were tracked: rebuild the best price from candles since entry
                            pos.peak_price = await self._best_price_since(row, side_i) or 0.0
                        prev_best = pos.peak_price or 0.0      # the target moves on earlier ticks' best price, so a
                        new_stop, best = sb_mod.swing_lock(    # touch of it on this tick is booked first (as on Delta)
                            side_i, pos.entry_price, pos.initial_stop_price or pos.stop_price, pos.stop_price,
                            pos.peak_price or 0.0, current_price, settings.swing_lock_mode,
                            settings.swing_lock_after_r, settings.swing_lock_trail_atr, settings.swing_lock_ladder,
                            settings.swing_lock_buffer_r)
                        pos.peak_price = best
                        trailing = False
                        if settings.swing_trail_after_r > 0:
                            new_stop, trailing = sb_mod.trail_past(
                                side_i, pos.entry_price, pos.initial_stop_price or pos.stop_price, new_stop, best,
                                settings.swing_trail_after_r, settings.swing_trail_r)
                        pos._trailing = trailing
                        if settings.swing_target_chase_after_r > 0:
                            new_target = sb_mod.chase_target(
                                side_i, pos.entry_price, pos.initial_stop_price or pos.stop_price, pos.target_price,
                                prev_best, settings.swing_target_chase_after_r, settings.swing_target_chase_gap_r)
                            if new_target != pos.target_price:
                                self._tick_notes.append(f"target {pos.target_price:.6g} -> {new_target:.6g}")
                                pos.target_price = new_target
                                await self._delta_call("on_target_change", pos.symbol, new_target,
                                                       self._spec_of_pos(pos))
                        if new_stop != pos.stop_price:
                            self._tick_notes.append(f"profit lock ({settings.swing_lock_mode}): "
                                                    f"stop {pos.stop_price:.6g} -> {new_stop:.6g}")
                            pos.stop_price = new_stop
                            await self._delta_call("on_stop_change", pos.symbol, new_stop, self._spec_of_pos(pos),
                                                   trailing)
                            in_profit = (new_stop > pos.entry_price) if side_i > 0 else (new_stop < pos.entry_price)
                            if in_profit or abs(new_stop - pos.entry_price) / pos.entry_price < 0.005:
                                pos.stop_moved_by_profit_lock = True       # exits are labelled profit_lock, not stop
                    init_stop = pos.initial_stop_price or pos.stop_price
                    side_w = 1 if getattr(pos.side, "value", pos.side) == "long" else -1
                    locked = swing and ((pos.stop_price > init_stop) if side_w > 0 else (pos.stop_price < init_stop))
                    if locked and settings.swing_lock_confirm_min and not getattr(pos, "_trailing", False):
                        # (past 3R the trailing stop fires on a touch, as tested; below it the 1 h confirmation)
                        # whipsaw guard: a locked stop fires only on a confirmed candle close beyond it; between
                        # closes only the original stop (and the target) can close the trade
                        locked_stop = pos.stop_price
                        if await self._closed_beyond(row.symbol, side_w, locked_stop, settings.swing_lock_confirm_min):
                            from analysis.paper_cycle import fees_for as _fees
                            from analysis.paper_trading import ExitReason, close_position
                            trade = close_position(pos, current_price, ExitReason.PROFIT_LOCK, now, _fees(pos.symbol), wallet)
                        else:
                            pos.stop_price = init_stop
                            trade = resolve_at_price(pos, current_price, now, cfg, wallet, lock=None)
                            if trade is None:
                                pos.stop_price = locked_stop
                    else:
                        trade = resolve_at_price(pos, current_price, now, cfg, wallet,
                                                 lock=None if swing else self._profit_lock())
                    if trade is None:
                        from analysis.paper_cycle import fees_for
                        fees = fees_for(pos.symbol)

                        # Smart 60-Minute Rule: cut stagnant loser/flat, trail profitable runner
                        atr_val = getattr(st, "atr_14", None) if st is not None else None
                        act_60m, lvl_60m = (pos.smart_60m_check(current_price, now, fees, atr=atr_val)
                                            if settings.smart_60m_enabled and not swing else (None, None))
                        if act_60m == "exit_stagnant":
                            from analysis.paper_trading import ExitReason, close_position
                            trade = close_position(pos, current_price, ExitReason.STAGNANT_TIMEOUT, now, fees, wallet)
                            self._tick_notes.append("Smart 60m rule: position flat/losing after 60 mins -> closed stagnant")
                            log.info("paper_trade_stagnant_timeout", symbol=pos.symbol, net=round(trade.net_pnl, 2))
                        elif act_60m == "trail_active":
                            self._tick_notes.append(f"Smart 60m rule: in profit after 60 mins -> trailing stop ratcheted to {lvl_60m:.6g}")
                            log.info("paper_trade_60m_trail_active", symbol=pos.symbol, new_stop=lvl_60m)

                    if trade is None and not swing:
                        # Smart Breakeven Ratchet: lock zero-risk stop at +0.8% move
                        if pos.apply_smart_breakeven_ratchet(current_price, fees):
                            self._tick_notes.append(f"Smart breakeven ratchet at +0.8%: stop locked at {pos.stop_price:.6g}")
                            log.info("paper_trade_breakeven_ratchet", symbol=pos.symbol, new_stop=pos.stop_price)

                        # 1. Dual Mode Trailing Ladder (TP1 partial 50% scale-out + R-ladder)
                        trail_moved, credit = pos.apply_dual_mode_trailing(current_price, fees)
                        if credit > 0:
                            wallet += credit
                            await repo._set_wallet(cycle.id, wallet)
                            self._tick_notes.append(f"TP1 partial 50% scale-out (+₹{credit:.2f} credited)")
                            log.info("paper_trade_tp1_scale_out", symbol=pos.symbol, credit=round(credit, 2), wallet=round(wallet, 2))

                        # 2. AI Sentiment Emergency Stop Ratchet
                        if st is not None:
                            ratcheted = pos.apply_ai_sentiment_stop_ratchet(current_price, st.sentiment_score, fees)
                            if ratcheted:
                                self._tick_notes.append(f"AI Sentiment stop ratchet applied (sentiment {st.sentiment_score:+.2f})")
                                log.info("paper_trade_sentiment_ratchet", symbol=pos.symbol, sentiment=st.sentiment_score, new_stop=pos.stop_price)

                        # The position survived the tick's exits. A losing one
                        # now has to justify staying open; a winning one has
                        # its trail set by the same confidence. Nothing here
                        # can defer an exit that already fired — by the time a
                        # stop is reached the loss is no longer bounded, so
                        # this runs only on what resolve_at_price left alive.
                        if st is not None:
                            trade = await self._review_open_position(
                                pos, st, cfg, now, wallet, repo)
                    events = _trade_changes(before, pos, cycle.id, now, current_price)
                    events += [_event(pos, cycle.id, now, "ai", note=n) for n in self._tick_notes]
                    if trade is None:
                        await repo.sync_position(row.id, pos)
                        await repo.add_trade_events(events)
                        live_ids[len(live)] = row.id
                        live.append(pos)
                        continue

                    wallet = trade.wallet_after
                    await repo.close_position_atomic(cycle.id, row.id, trade, wallet)
                    if getattr(pos, "trade_mode", "") == "swing":
                        dres = await self._delta_call("on_paper_close", pos.symbol, trade.reason.value,
                                                      self._spec_of_pos(pos))
                        if not dres or dres.get("ok") or dres.get("reason") == "not_open_on_delta":
                            await self._channel_post("close", pos.symbol, trade.reason.value, trade.net_pnl > 0)
                    events.append(_event(
                        pos, cycle.id, now, "closed", "exit", new=f"{trade.exit_price:.6g}",
                        note=(f"{trade.reason.value} · net ₹{trade.net_pnl:+.2f} "
                              f"({trade.return_on_margin * 100:+.1f}% on margin) · "
                              f"fees ₹{trade.fees_paid:.2f}")))
                    await repo.add_trade_events(events)
                    # Post-mortem runs detached: the trade is already closed and
                    # recorded, so a slow or failing reviewer must not hold up
                    # the rest of the tick or the positions still to resolve.
                    swing_note = settings.trade_notes_enabled and getattr(pos, "trade_mode", "") == "swing"
                    if swing_note:                    # AI plan step 7 replaces the Groq post-mortem for swing trades
                        asyncio.create_task(self._close_trade_note(pos, row, trade, cycle.id, pcfg.alert_telegram))
                    elif (settings.groq_postmortem_enabled
                            and self.groq_sentinel.postmortem_available):
                        asyncio.create_task(self._review_closed_trade(trade, row))
                    log.info("paper_trade_closed", symbol=pos.symbol,
                             reason=trade.reason.value, net=round(trade.net_pnl, 2),
                             wallet=round(wallet, 2))
                    if pcfg.alert_telegram:
                        await self.notifier.send_text(
                            format_paper_trade(trade, wallet), parse_mode=ParseMode.HTML)

                cstate = CycleState(cycle_id=cycle.id, wallet=wallet,
                                    peak_wallet=cycle.peak_wallet,
                                    positions=live, position_ids=live_ids)

                # 2a. The swing book opens first: fill any Limit-on-Retest orders, then process new signals.
                await self._process_retest_orders(cstate, cycle, cfg, now, pcfg, repo, states)
                await self._open_swing_signals(cstate, cycle, cfg, now, pcfg, repo, states)
                if settings.swing_grid_enabled:
                    await self._tick_grid_sleeve(now, states)
                wallet = cstate.wallet

                # 2. Consider new positions from queued signals.
                pending = list(self._pending_paper_signals)
                self._pending_paper_signals.clear()

                # Around FOMC / CPI / jobs releases and after confident
                # high-impact news, price spikes both ways within seconds and
                # takes out stops sized for an ordinary hour. Stand aside;
                # open positions keep their stops.
                blackout = self._blackout(now)
                event_bias = None
                if blackout is not None and pending and not settings.event_bias_mode:
                    log.info("paper_trades_blackout", event_name=blackout.name,
                             kind=blackout.kind, skipped=len(pending))
                    for _sig, _st in pending:
                        await self._mark_skipped(_sig.log_id, "news_blackout")
                    pending = []
                elif blackout is not None:
                    # Trade through it with the crowd's bias (owner, 26 Sep):
                    # only signals against a confident bias are skipped.
                    event_bias = self._event_bias_for(blackout, states)

                from analysis.paper_cycle import reprice_signal
                from analysis.protections import RecentTrade, check_entry
                from analysis.scalp_levels import ScalpConfig
                max_age = ScalpConfig().max_signal_age_seconds
                protect = self._protection_config()
                recent: list = []
                day_start_wallet = 0.0
                if pending and protect.enabled:
                    rows_t = await repo.get_cycle_trades(cycle.id, 50)
                    recent = [RecentTrade(t.symbol, t.closed_at, t.net_pnl, getattr(t, "direction", ""))
                              for t in rows_t if t.closed_at is not None]
                    today0 = now.replace(tzinfo=None, hour=0, minute=0, second=0,
                                         microsecond=0)
                    pnl_today = sum(t.net_pnl for t in recent if t.closed_at >= today0)
                    equity = wallet + sum(p.margin for p in cstate.positions)
                    day_start_wallet = equity - pnl_today
                # Best deal first: on a tick with several signals, the one
                # most worth its costs gets the slot (owner's rule, 26 Sep).
                from analysis.deal_scanner import (
                    book_full,
                    deal_score,
                    target_roe_pct,
                    volatility_classes,
                )
                from analysis.paper_cycle import fees_for as _fees_for
                pending.sort(key=lambda p: -deal_score(p[0], _fees_for(p[0].symbol)
                                                        .round_trip_pct()))
                vol_class = volatility_classes({
                    sym: (s_.atr_14 / s_.current_price * 100 if s_.current_price > 0 else 0)
                    for sym, s_ in states.items()})
                for sig, st in pending:
                    log_id = sig.log_id   # captured before reprice_signal can null sig out
                    if not _family_may_trade(sig):
                        await self._mark_skipped(log_id, "shadow_only")
                        continue
                    if st.current_price <= 0:
                        await self._mark_skipped(log_id, "no_live_price")
                        continue
                    if event_bias is not None:
                        from analysis.event_bias import allows
                        if not allows(sig.direction, event_bias):
                            log.info("paper_trade_skipped", symbol=sig.symbol,
                                     reason="against_news_bias", bias=event_bias["bias"],
                                     event_name=blackout.name)
                            await self._mark_skipped(log_id, "against_news_bias")
                            continue
                    full = (book_full(cstate.positions, settings.premium_roe_pct)
                            if settings.premium_fills_book else None)
                    if full is not None:
                        log.info("paper_trade_skipped", symbol=sig.symbol,
                                 reason="book_full_premium", holding=full.symbol)
                        await self._mark_skipped(log_id, "book_full_premium")
                        continue
                    max_intraday = getattr(settings, "max_concurrent_intraday", 3)
                    active_intraday = sum(1 for p in cstate.positions if getattr(p, "trade_mode", "intraday") == "intraday")
                    if getattr(sig, "trade_mode", "intraday") == "intraday" and active_intraday >= max_intraday:
                        log.info("paper_trade_skipped", symbol=sig.symbol, reason="max_concurrent_intraday_reached",
                                 active=active_intraday, limit=max_intraday)
                        await self._mark_skipped(log_id, f"max_intraday_trades_{active_intraday}/{max_intraday}")
                        continue

                    sig, why_not = reprice_signal(sig, st.current_price, now, max_age)
                    if sig is None:
                        log.info("paper_trade_skipped", symbol=st.symbol, reason=why_not)
                        await self._mark_skipped(log_id, why_not)
                        continue
                    sig = self._apply_sentiment(sig, st.funding_rate_per_8h)
                    if getattr(sig, "candidate_role", "") == "mirror_shadow":
                        log.info("paper_trade_skipped", symbol=sig.symbol, reason="counter_trend_short_shadow_held",
                                 confidence=sig.confidence)
                        await self._mark_skipped(log_id, "counter_trend_short_shadow_held")
                        continue
                    ok, _why = should_open(sig, cfg, cstate, now)
                    if ok:
                        from analysis.instruments import spec_for
                        ok, _why = check_entry(
                            now.replace(tzinfo=None), sig.symbol, sig.direction, recent,
                            day_start_wallet, cstate.positions, protect,
                            is_crypto=spec_for(sig.symbol).kind == "crypto",
                            sentiment_score=st.sentiment_score)
                    if not ok:
                        log.info("paper_trade_skipped", symbol=sig.symbol, reason=_why)
                        await self._mark_skipped(log_id, _why)
                        continue
                    atr_pct = (st.atr_14 / st.current_price
                               if st.current_price > 0 and st.atr_14 > 0 else None)
                    # The event-precedent brief's extended hold: only for a
                    # trade the engine already flagged, and only while the
                    # setting that turns extension on is still on (it may
                    # have been flipped off between detection and open).
                    extended_hold = (
                        settings.event_precedent_extended_hold_minutes
                        if (settings.event_precedent_extended_hold_enabled
                            and getattr(sig, "precedent_extended_hold", False))
                        else None)
                    pos = open_from_signal(sig, cfg, cstate, now, pcfg.usdt_inr, atr_pct,
                                           protect=protect, extended_hold_minutes=extended_hold)
                    if pos is None:
                        # open_from_signal's own gates (stop_inside_fees,
                        # liquidation_too_near, below_one_lot, target_not_
                        # viable) already log a reason; margin<=0 is the one
                        # silent case, and the only one left once this is
                        # reached — see analysis/paper_cycle.open_from_signal.
                        await self._mark_skipped(log_id, "no_free_margin")
                        continue
                    cstate.wallet -= pos.margin
                    wallet = cstate.wallet
                    row = await repo.open_position_atomic(cycle.id, pos, wallet)
                    risk = abs(pos.entry_price - pos.stop_price) / pos.entry_price * 100
                    roe = target_roe_pct(pos)
                    premium = (settings.premium_fills_book
                               and roe >= settings.premium_roe_pct)
                    await repo.add_trade_events([_event(
                        pos, cycle.id, now, "opened", "entry", new=f"{pos.entry_price:.6g}",
                        note=(f"{pos.side.value} {sig.signal_type} at {sig.confidence:.0%} · "
                              f"stop {pos.stop_price:.6g} ({risk:.2f}% away) · target "
                              f"{pos.target_price:.6g} · {pos.leverage:.0f}x · margin "
                              f"₹{pos.margin:.0f} · quoted {sig.current_price:.6g} · "
                              f"{vol_class.get(pos.symbol, 'unknown')} coin · target pays "
                              f"{roe:.0f}% on margin"
                              + (" · PREMIUM: book full until this closes" if premium
                                 else "")
                              + (f" · news: {blackout.name[:60]} → {event_bias['bias']} "
                                 f"({event_bias['confidence']:.2f}, {event_bias['source']})"
                                 if event_bias else "")
                              + (f" · extended hold: {extended_hold:.0f}m (event precedent)"
                                 if extended_hold else "")))])
                    cstate.position_ids[len(cstate.positions)] = row.id
                    cstate.positions.append(pos)
                    log.info("paper_trade_opened", symbol=pos.symbol,
                             side=pos.side.value, margin=round(pos.margin, 2),
                             confidence=pos.confidence)
                    if pcfg.alert_telegram:
                        arrow = "LONG 🟢" if pos.side.value == "long" else "SHORT 🔴"
                        await self.notifier.send_text(
                            f"📝 <b>Paper Trade Opened</b>\n"
                            f"<b>{pos.symbol.upper()}</b> · {arrow}\n"
                            f"Entry <b>${pos.entry_price:,.4f}</b> · "
                            f"Margin <b>₹{pos.margin:,.0f}</b> ({pos.leverage:.0f}x)\n"
                            f"Target <b>${pos.target_price:,.4f}</b> · "
                            f"Stop <b>${pos.stop_price:,.4f}</b>",
                            parse_mode=ParseMode.HTML,
                        )

                await repo.update_cycle_wallet(cycle.id, wallet)

                # 2b. Owner's profit sweep: withdraw from free cash when equity reaches the line
                wallet = await self._maybe_sweep(repo, cycle, cstate, wallet, pcfg)

                # 3. Has the cycle finished?
                outcome = cycle_outcome(wallet + sum(p.margin for p in cstate.positions),
                                        cfg, len(cstate.positions))
                if outcome:
                    await repo.end_cycle(cycle.id, outcome)
                    trades = await repo.get_cycle_trades(cycle.id)
                    log.info("paper_cycle_ended", cycle_id=cycle.id,
                             outcome=outcome, trades=len(trades),
                             wallet=round(wallet, 2))
                    if pcfg.alert_telegram:
                        await self.notifier.send_text(
                            format_cycle_end(cycle, outcome, summarise(trades, wallet, cfg)),
                            parse_mode=ParseMode.HTML)
            # A just-opened or just-closed trade should show up the moment
            # this tick commits, not after /api/paper's or /api/pipeline's
            # cache expires.
            from scheduler import cache
            cache.invalidate("paper_db_snapshot", "pipeline_db_read")
            import time as _t
            self._paper_tick_last_ok = _t.time()
            self._paper_tick_errors = 0
        except Exception:
            self._paper_tick_errors += 1
            log.exception("paper_trading_job_failed")

    async def _weekly_forward_report_job(self) -> None:
        """Roadmap F-2: forward results per strategy, wallet, withdrawals and skip reasons, every Monday."""
        try:
            from sqlalchemy import func, select

            from analysis import strategy_registry as reg_mod
            from analysis.weekly_report import format_weekly_report
            from storage.models import CryptoSignalLog, PaperWithdrawal
            week_ago = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=7)
            async with AsyncSessionFactory() as session:
                repo = Repository(session)
                cycle = await repo.get_running_cycle()
                if cycle is None:
                    return
                trades = [t for t in await repo.get_cycle_trades(cycle.id)
                          if str(getattr(t, "signal_type", "")).startswith("swing_")]
                rows = await repo.get_open_positions(cycle.id)
                registry = await reg_mod.load(session)
                withdrawn = (await session.execute(select(func.coalesce(func.sum(PaperWithdrawal.amount), 0.0))
                                                   .where(PaperWithdrawal.cycle_id == cycle.id))).scalar() or 0.0
                skips = dict((await session.execute(
                    select(CryptoSignalLog.skip_reason, func.count()).where(
                        CryptoSignalLog.signal_type.like("swing_%"), CryptoSignalLog.timestamp >= week_ago,
                        CryptoSignalLog.skip_reason != "").group_by(CryptoSignalLog.skip_reason))).all())
            equity = cycle.wallet + sum(r.margin for r in rows)
            week = [t for t in trades if t.closed_at and t.closed_at.replace(tzinfo=None) >= week_ago]
            await self.notifier.send_text(format_weekly_report(registry, trades, equity, cycle.starting_wallet,
                                                               withdrawn, week, skips))
        except Exception:
            log.exception("weekly_forward_report_failed")

    async def _closed_beyond(self, symbol: str, side: int, stop: float, minutes: int) -> bool:
        """True if the last CLOSED candle of `minutes` (Delta India) closed beyond the stop: at or below it for a
        long, at or above it for a short. Cached per candle; on a data failure the stop is NOT confirmed (the
        original stop still protects the trade)."""
        res = {60: "1h", 240: "4h", 15: "15m", 30: "30m"}.get(minutes, "1h")
        key = (symbol, res)
        now = datetime.now(UTC)
        cache = getattr(self, "_close_cache", {})
        self._close_cache = cache
        hit = cache.get(key)
        bar_end = now.replace(minute=0, second=0, microsecond=0) if res == "1h" else None
        if hit and hit[0] == bar_end and bar_end is not None:
            close = hit[1]
        else:
            try:
                bars = await self.delta_market.fetch_candles(symbol, res, limit=3)
                span = timedelta(minutes=minutes)
                closed = [b for b in bars if b["timestamp"] + span <= now]
                if not closed:
                    return False
                close = closed[-1]["close"]
                cache[key] = (bar_end, close)
            except Exception as e:  # noqa: BLE001
                log.warning("lock_confirm_unavailable", symbol=symbol, error=str(e)[:120])
                return False
        return close <= stop if side > 0 else close >= stop

    async def _best_price_since(self, row, side: int) -> float | None:
        """Best price (high for a long, low for a short) since the position opened, from Delta candles,
        so the profit ladder sees the move that happened before peaks were tracked. None if unavailable."""
        try:
            opened = row.opened_at.replace(tzinfo=UTC)
            minutes = max(1, int((datetime.now(UTC) - opened).total_seconds() / 60) + 1)
            res, per = ("1m", 1) if minutes <= 2000 else ("5m", 5) if minutes <= 10_000 else ("1h", 60)
            bars = await self.delta_market.fetch_candles(row.symbol, res, limit=minutes // per + 2)
            bars = [x for x in bars if x["timestamp"] >= opened]
            if not bars:
                return None
            return max(x["high"] for x in bars) if side > 0 else min(x["low"] for x in bars)
        except Exception as e:  # noqa: BLE001
            log.warning("best_price_backfill_failed", symbol=row.symbol, error=str(e)[:120])
            return None

    async def _real_funding(self, row, now) -> float | None:
        """Funding paid (+) or received (-) so far on an open position, from Delta India's real rates.
        None (flat estimate) if the rates cannot be fetched."""
        from analysis import funding as fmod
        try:
            opened = fmod.epoch(row.opened_at)
            now_s = fmod.epoch(now)
            if not fmod.settlements(opened, now_s):
                return 0.0
            rates = await fmod.fetch_rates(row.symbol, int(opened), int(now_s))
            side = 1 if row.side == "long" else -1
            notional = row.coin_qty * row.entry_price * row.usdt_inr
            return fmod.accrued(side, notional, opened, now_s, rates)
        except Exception as e:  # noqa: BLE001 - never block the tick on a funding lookup
            log.warning("real_funding_unavailable", symbol=row.symbol, error=str(e)[:120])
            return None

    async def _maybe_sweep(self, repo, cycle, cstate, wallet: float, pcfg) -> float:
        """Withdraw paper_sweep_amount when equity >= paper_sweep_at and free cash covers it. Returns the wallet."""
        at, amount = settings.paper_sweep_at, settings.paper_sweep_amount
        equity = wallet + sum(p.margin for p in cstate.positions)
        if not at or amount <= 0 or equity < at or wallet < amount:
            return wallet
        from storage.models import PaperWithdrawal
        wallet -= amount
        cstate.wallet = wallet
        repo.session.add(PaperWithdrawal(cycle_id=cycle.id, amount=amount, equity_before=equity, wallet_after=wallet))
        await repo.update_cycle_wallet(cycle.id, wallet)
        log.info("paper_profit_withdrawn", amount=amount, equity_before=round(equity, 2), wallet=round(wallet, 2))
        if pcfg.alert_telegram:
            try:
                await self.notifier.send_text(f"💰 Paper profit withdrawn: ₹{amount:,.0f} (equity was ₹{equity:,.0f}, "
                                              f"free cash now ₹{wallet:,.0f})")
            except Exception:  # noqa: BLE001
                pass
        return wallet

    async def _candle_refresh_job(self) -> None:
        """Keep market_candles current. Nothing live reads it (trading uses in-memory candles), but the
        status pages and later analyses do, and it had silently stopped at the last manual backfill."""
        if not settings.candle_refresh_enabled:
            return
        from collectors.binance_history import BinanceHistory
        now = datetime.now(UTC)
        states = await self.crypto_store.get_all()
        saved, from_binance = 0, 0
        for st in states:
            for interval, back in (("5m", timedelta(hours=3)), ("1h", timedelta(hours=8))):
                try:
                    # Delta India first (owner, 18 Oct 2026: Delta is the default for every data); Binance only if
                    # Delta returns nothing for this coin
                    rows = await self._delta_closed_bars(st.symbol, interval, back, now)
                    if rows:
                        async with AsyncSessionFactory() as session:
                            saved += await Repository(session).save_candles(rows)
                        continue
                    from_binance += 1
                    async for batch in BinanceHistory().fetch_range(st.symbol.upper(), interval, now - back, now):
                        async with AsyncSessionFactory() as session:
                            saved += await Repository(session).save_candles(batch)
                except Exception as e:  # noqa: BLE001 - a coin failing must not stop the rest
                    log.warning("candle_refresh_failed", symbol=st.symbol, interval=interval, error=str(e)[:120])
        log.info("candle_refresh_done", saved=saved, binance_fallbacks=from_binance)

    async def _delta_closed_bars(self, symbol: str, interval: str, back: timedelta, now: datetime) -> list[dict]:
        """Closed Delta India bars of the last `back`, as market_candles rows; [] when Delta did not answer."""
        step = {"5m": 300, "1h": 3600}.get(interval, 3600)
        bars = await self.delta_market.fetch_candles(symbol, interval, limit=int(back.total_seconds() // step) + 2)
        return delta_rows_for_store(bars, symbol, interval, now)

    _SWING_SEEN_FILE = "data/swing_seen.json"

    def _load_swing_seen(self) -> dict:
        try:
            return {k: int(v) for k, v in json.loads(Path(self._SWING_SEEN_FILE).read_text()).items()}
        except (OSError, ValueError):
            return {}

    def _save_swing_seen(self) -> None:
        try:
            p = Path(self._SWING_SEEN_FILE)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._swing_seen))
            tmp.replace(p)
        except OSError:
            pass

    def _swing_account_guard(self, closed_swing_trades, now, equity: float, daily_loss_pct: float | None = None,
                             streak_pause: bool = True) -> str | None:
        """Daily-loss limit and losing-streak pause for the swing book (sized for 3% risk trades, not the intraday
        3% daily limit, which one swing stop-out would already reach). Returns a skip reason or None.
        daily_loss_pct (percent) overrides swing_daily_loss_pct; streak_pause=False keeps only the daily limit (the
        live book has no streak pause)."""
        from analysis.protections import RecentTrade, losing_streak
        today0 = now.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        today = [RecentTrade(t.symbol, (t.closed_at.replace(tzinfo=None) if t.closed_at.tzinfo else t.closed_at),
                             t.net_pnl, getattr(t, "side", "")) for t in closed_swing_trades
                 if t.closed_at is not None and (t.closed_at.replace(tzinfo=None) if t.closed_at.tzinfo else t.closed_at) >= today0]
        lost = -sum(t.net_pnl for t in today)
        start = equity + lost
        limit = settings.swing_daily_loss_pct if daily_loss_pct is None else daily_loss_pct
        if start > 0 and limit > 0 and lost >= start * limit / 100.0:
            return "daily_loss_limit"
        if not streak_pause:
            return None
        streak, last = losing_streak(today)
        if (streak >= settings.swing_streak_pause_after and last is not None
                and now.replace(tzinfo=None) - last < timedelta(minutes=settings.swing_streak_pause_minutes)):
            return "losing_streak_pause"
        return None

    @staticmethod
    def _live_slots_used(positions, live_coins: set[str]) -> int:
        """Slots the live Delta book is using. While real money is on, its own open positions decide - so paper opens a
        live coin exactly when live has room, and trades paper still holds from before live started never block it
        (18 Oct 2026: paper held 5 such trades, live none). Otherwise paper's own swing trades on live coins."""
        if (settings.delta_india_mode or "").lower() == "live" and settings.delta_india_live_orders:
            try:
                from execution.delta_book import STATE_PATH
                return len(json.loads(STATE_PATH.read_text()).get("positions") or {})
            except (OSError, ValueError):
                pass
        return sum(1 for p in positions if getattr(p, "trade_mode", "") == "swing" and p.symbol.lower() in live_coins)

    _CLOSE_REQUESTS = "data/paper_close_requests.json"

    def _manual_close_request(self, row) -> dict | None:
        """The owner's request to close this open paper trade, if any: data/paper_close_requests.json holds
        [{"symbol": "xrpusdt", "opened_at": "2026-10-15T04:03", "why": "..."}]; opened_at (a prefix) picks one trade
        when the coin has more than one. A missing or unreadable file means no requests."""
        try:
            reqs = json.loads(Path(self._CLOSE_REQUESTS).read_text())
        except (OSError, ValueError):
            return None
        opened = (row.opened_at.replace(tzinfo=None) if row.opened_at.tzinfo else row.opened_at).isoformat()
        for r in reqs if isinstance(reqs, list) else []:
            if (isinstance(r, dict) and str(r.get("symbol", "")).lower() == row.symbol.lower()
                    and opened.startswith(str(r.get("opened_at") or ""))):
                return r
        return None

    def _manual_close_done(self, row, trade) -> None:
        """Take the request off the list and keep a record of it (data/paper_close_requests_done.jsonl)."""
        req = self._manual_close_request(row)
        try:
            reqs = json.loads(Path(self._CLOSE_REQUESTS).read_text())
            reqs = [r for r in reqs if r != req]
            Path(self._CLOSE_REQUESTS).write_text(json.dumps(reqs, indent=1))
            with open("data/paper_close_requests_done.jsonl", "a") as f:
                f.write(json.dumps({**(req or {}), "closed_at": datetime.now(UTC).isoformat(timespec="seconds"),
                                    "exit_price": trade.exit_price, "net_pnl": round(trade.net_pnl, 2)}) + "\n")
        except (OSError, ValueError, TypeError) as e:
            log.warning("paper_close_request_not_cleared", symbol=row.symbol, error=str(e)[:120])

    def _delta_usd_inr(self) -> float:
        """Delta India's own INR-per-USD rate, as last read from a Delta wallet (live or demo); the saved fallback
        until one has been read. Paper trades that copy the live book convert at this rate, not paper_usdt_inr."""
        rate = getattr(self, "_delta_rate", 0.0) or 0.0
        return float(rate) if 50 < rate < 200 else float(settings.delta_india_usd_inr or 85.0)

    async def _perp_prices(self) -> dict:
        """Mark/last prices for every symbol, one call, cached 10 s.

        Delta India when delta_only_mode is on; else Binance USD-M. Keys are
        Binance-shaped (BTCUSDT) either way so callers stay unchanged.
        """
        import time as _t
        cache = self.__dict__.setdefault("_perp_cache", {"t": 0.0, "v": {}})
        if _t.time() - cache["t"] < 10 and cache["v"]:
            return cache["v"]
        if getattr(settings, "delta_only_mode", False):
            try:
                v = await self.delta_market.fetch_mark_prices()
                if v:
                    cache.update(t=_t.time(), v=v)
            except Exception as e:  # noqa: BLE001
                log.warning("delta_perp_prices_failed", error=str(e)[:120])
            return cache["v"]
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get("https://fapi.binance.com/fapi/v1/ticker/price")
                r.raise_for_status()
                cache.update(t=_t.time(), v={x["symbol"]: float(x["price"]) for x in r.json() if float(x["price"]) > 0})
        except Exception as e:  # noqa: BLE001
            log.warning("perp_prices_failed", error=str(e)[:120])
        return cache["v"]

    async def _daily_bars(self, client, symbol: str, now_ms: int):
        """Closed daily bars for the regime check, fetched once per UTC day per coin."""
        from analysis import swing_book as sb
        day = now_ms // 86_400_000
        hit = self._regime_daily.get(symbol)
        if hit and hit[0] == day:
            return hit[1]
        b = await sb.fetch_bars(client, symbol, now_ms, "1d", limit=500)
        self._regime_daily[symbol] = (day, b)
        return b

    async def _regime_verdict(self, client, symbol: str, now_ms: int, direction: str | None = None,
                              sentiment_score: float | None = None):
        """analysis.regime_gate verdict for a swing signal, or None if the check is off or data is missing.
        Never raises: a failed fetch must not stop a signal."""
        mode = settings.swing_regime_filter
        if mode not in ("shadow", "on", "dynamic"):
            return None
        from analysis import regime_gate
        try:
            btc = await self._daily_bars(client, "BTCUSDT", now_ms)
            coin = await self._daily_bars(client, symbol, now_ms)
            mi = getattr(self, "market_intel", None)
            v = regime_gate.judge(btc.c if btc is not None else None,
                                  coin.h if coin is not None else None, coin.l if coin is not None else None,
                                  coin.c if coin is not None else None,
                                  settings.swing_regime_vol_rank_max, settings.swing_regime_adx_max,
                                  direction=direction,
                                  allow_with_trend=settings.swing_regime_allow_with_trend,
                                  dynamic_mode=(mode == "dynamic"),
                                  min_votes=settings.swing_regime_min_votes,
                                  intel=mi.latest if mi is not None else None,
                                  sentiment_score=sentiment_score)
            self._regime_now = {"btc_vol_rank": v.btc_vol_rank, "btc_trend": v.btc_trend, "mode": mode, "at": now_ms}
            return v
        except Exception as e:  # noqa: BLE001
            log.warning("regime_check_failed", symbol=symbol, error=str(e)[:120])
            return None

    async def _swing_scan_job(self) -> None:
        """Every few minutes: evaluate the swing strategies on each coin's last CLOSED 4h bar.
        A fresh signal (bar closed within swing_signal_max_age_minutes) is queued for the paper job."""
        if not settings.swing_enabled:
            return
        import httpx

        from analysis import swing_book as sb
        from analysis.lab.runner import CRYPTO
        try:
            problems = sb.spec_problems(settings.swing_strategies)
            if problems:
                log.error("swing_config_invalid", problems=problems)
                key = settings.swing_strategies
                if getattr(self, "_swing_config_alerted", None) != key:
                    self._swing_config_alerted = key
                    try:
                        await self.notifier.send_text("⚠️ Swing strategy setting has mistakes"
                                                      + (", swing trading paused" if settings.swing_config_fail_closed
                                                         else ", bad entries skipped") + ":\n- " + "\n- ".join(problems))
                    except Exception:  # noqa: BLE001
                        pass
                if settings.swing_config_fail_closed:
                    return
            specs = sb.parse_specs(settings.swing_strategies)
            live_tfs = set(sb.timeframes(specs))
            cand = [c for c in sb.parse_specs(settings.swing_candidate_strategies or "") if c[0] not in live_tfs]
            if settings.swing_registry:                       # plan 2.3: one registry row + forward clock per spec
                try:
                    from analysis import strategy_registry as reg_mod
                    async with AsyncSessionFactory() as session:
                        for note in await reg_mod.sync(session, specs):
                            log.info("strategy_registry", note=note)
                except Exception as e:  # noqa: BLE001 - registry trouble must not stop the scan
                    log.warning("strategy_registry_sync_failed", error=str(e)[:160])
            states = {st.symbol: st for st in await self.crypto_store.get_all()}
            extra = [x.strip().upper() for x in (settings.swing_extra_symbols or "").split(",") if x.strip()]
            symbols = [s_ for s_ in dict.fromkeys(CRYPTO + extra) if s_.lower() in states]
            now = datetime.now(UTC)
            now_ms = int(now.timestamp() * 1000)
            from analysis.lab.data import INTERVAL_MS
            async with httpx.AsyncClient() as client:
              await self._regime_verdict(client, "BTCUSDT", now_ms)
              for tf in sb.timeframes(specs + cand):
                for sym in symbols:
                    try:
                        b = await sb.fetch_bars(client, sym, now_ms, tf)
                    except Exception as e:  # noqa: BLE001 - one coin failing must not stop the rest
                        log.warning("swing_fetch_failed", symbol=sym, tf=tf, error=str(e)[:120])
                        continue
                    if b is None:
                        continue
                    last = int(b.t[-1])
                    key = f"{sym}@{tf}"
                    if not self._swing_seen:
                        self._swing_seen = self._load_swing_seen()      # plan L6: survive restarts
                    if self._swing_seen.get(key) == last:
                        continue
                    self._swing_seen[key] = last
                    self._save_swing_seen()
                    setup = sb.evaluate(b, specs + cand)
                    age_min = (now_ms - (last + INTERVAL_MS[tf])) / 60000
                    self._swing_last[key] = {"bar_close": last + INTERVAL_MS[tf], "signal": setup.strategy if setup else None,
                                             "side": setup.side if setup else 0, "age_min": round(age_min, 1)}
                    if setup is None:
                        continue
                    if age_min > settings.swing_signal_max_age_minutes:
                        log.info("swing_signal_stale", symbol=sym, tf=tf, strategy=setup.strategy, age_min=round(age_min))
                        continue
                    st = states.get(sym.lower())
                    price = st.current_price if st is not None and st.current_price > 0 else setup.close
                    sig = sb.to_signal(setup, price, now)
                    if sig is not None and st is not None:
                        # record the news score the engine had at signal time (18 Oct 2026: every swing signal
                        # stored 0, so news vs trade outcome could never be measured)
                        sig.sentiment_score = float(getattr(st, "sentiment_score", 0.0) or 0.0)
                    if sig is None:
                        log.info("swing_signal_stop_too_wide", symbol=sym, strategy=setup.strategy)
                        if tf in live_tfs:
                            from analysis.crypto_signal import CryptoSignal
                            dist = sb.STOP_ATR * setup.atr
                            raw_sig = CryptoSignal(
                                symbol=setup.symbol.lower(),
                                signal_type=f"swing_{setup.strategy}",
                                direction="long" if setup.side > 0 else "short",
                                trigger_description=f"{setup.strategy} {tf} stop > {sb.MAX_STOP_PCT * 100:.0f}%",
                                confidence=0.8, current_price=price,
                                target_price=price + setup.side * sb.REWARD_RISK * dist,
                                stop_loss=price - setup.side * dist,
                                edge_pct=0.0, stake_pct=0.0, timeframe=tf,
                                sentiment_score=float(getattr(st, "sentiment_score", 0.0) or 0.0) if st else 0.0,
                                indicators_summary=f"atr{tf}={setup.atr:.6g} bar_close={setup.close:.6g}",
                                timestamp=now, trade_mode="swing", leverage_suggested=1.0,
                            )
                            log_id = await self._log_signal(raw_sig)
                            await self._mark_skipped(log_id, "stop_too_wide")
                        continue
                    verdict = await self._regime_verdict(client, sym, now_ms, direction=sig.direction,
                                                         sentiment_score=sig.sentiment_score)
                    sig.regime = verdict
                    if verdict is not None:
                        sig.indicators_summary = f"{sig.indicators_summary} | {verdict.tag()}"
                        self._swing_last[key]["regime"] = verdict.as_dict()
                    # basic rating from the backtest (recorded only; compared with outcomes before it may decide)
                    from analysis.signal_rating import rate as _rate
                    from analysis.signal_rating import tag as _rtag
                    if tf not in live_tfs:
                        # paper candidate only (28 Oct 2026): logged for the candidates book, never traded
                        log_id = await self._log_signal(sig)
                        await self._mark_skipped(log_id, "paper_candidate_only")
                        log.info("swing_candidate_signal", symbol=sym, tf=tf, strategy=setup.strategy,
                                 side=sig.direction, price=price)
                        continue
                    sig.rating = _rate(sig.signal_type, sig.timeframe, sym,
                                       getattr(verdict, "btc_vol_rank", None) if verdict is not None else None)
                    sig.indicators_summary = f"{sig.indicators_summary} | {_rtag(sig.rating)}"
                    self._swing_last[key]["rating"] = sig.rating
                    if not settings.paper_trading_enabled:          # plan L7: nothing would ever open them
                        continue
                    self._pending_swing = self._pending_swing[-49:] + [sig]
                    log.info("swing_signal", symbol=sym, tf=tf, strategy=setup.strategy, side=sig.direction,
                             price=price, stop=sig.stop_loss, target=sig.target_price,
                             regime=verdict.tag() if verdict is not None else "off",
                             rating=sig.rating["grade"], expected_r=sig.rating["expected_r"])
            import time as _t
            self._swing_scan_last_ok = _t.time()
            self._swing_scan_errors = 0
        except Exception:
            self._swing_scan_errors += 1
            log.exception("swing_scan_failed")

    async def _open_swing_signals(self, cstate, cycle, cfg, now, pcfg, repo, states) -> None:
        """Open queued swing signals: one position per coin, at most swing_max_open, sized so a stop-out
        costs the adaptive risk share of the wallet at the lowest leverage the free margin allows."""
        if not self._pending_swing:
            return
        from analysis import swing_book as sb
        from analysis.paper_cycle import fees_for, spec_for, stop_out_costs
        from analysis.paper_trading import Side, open_position
        # strongest strategy/coin + relative-strength momentum first
        btc_st = states.get("btcusdt")
        btc_chg = getattr(btc_st, "price_change_24h_pct", None) if btc_st is not None else None

        def _rank_key(s_):
            st_ = states.get(s_.symbol)
            chg_ = getattr(st_, "price_change_24h_pct", None) if st_ is not None else None
            return -(sb.priority(s_.signal_type, s_.timeframe, s_.symbol)
                     + sb.rel_strength_bonus(s_.direction, chg_, btc_chg))

        sigs = sorted(self._pending_swing, key=_rank_key)
        self._pending_swing.clear()
        excluded = {x.strip().lower() for x in settings.swing_exclude_symbols.split(",") if x.strip()}
        closed = sorted([t for t in await repo.get_cycle_trades(cycle.id)
                         if str(getattr(t, "signal_type", "")).startswith("swing_")],
                        key=lambda t: t.closed_at)
        dd, streak = sb.book_state(closed)
        registry = {}
        if settings.swing_registry:                           # plan 2.4: drawdown alarm, then who may trade
            from analysis import strategy_registry as reg_mod
            try:
                async with AsyncSessionFactory() as session:
                    for msg in await reg_mod.check_promotions(session, closed, settings.swing_promote_min_trades,
                                                              settings.swing_promote_t):
                        log.info("swing_spec_promoted", note=msg)
                        try:
                            await self.notifier.send_text("✅ Swing strategy promoted on forward results\n" + msg)
                        except Exception:  # noqa: BLE001
                            pass
                    for msg in await reg_mod.check_alarms(session, closed, settings.swing_dd_alarm_factor):
                        log.warning("swing_spec_paused", note=msg)
                        try:
                            await self.notifier.send_text("⏸️ Swing strategy paused by its drawdown alarm\n" + msg)
                        except Exception:  # noqa: BLE001
                            pass
                    registry = await reg_mod.load(session)
            except Exception as e:  # noqa: BLE001
                log.warning("strategy_registry_unavailable", error=str(e)[:160])
        open_syms = {p.symbol for p in cstate.positions}
        n_swing = sum(1 for p in cstate.positions if getattr(p, "trade_mode", "") == "swing")
        equity0 = cstate.wallet + sum(p.margin for p in cstate.positions)
        mirror = bool(settings.paper_mirrors_live)        # paper runs on the live Delta book's rules (owner 18 Oct)
        live_coins = {x.strip().lower() for x in (settings.delta_live_coins or "").split(",") if x.strip()}
        n_live_slots = self._live_slots_used(cstate.positions, live_coins)
        if mirror:
            guard_block = self._swing_account_guard(closed, now, equity0,
                                                    daily_loss_pct=settings.delta_india_daily_loss_pct * 100,
                                                    streak_pause=False)
        else:
            guard_block = self._swing_account_guard(closed, now, equity0) if settings.swing_account_guards else None
        blackout = self._blackout(now) if settings.swing_news_guard else None
        news_bias = self._event_bias_for(blackout, states) if (blackout is not None and settings.event_bias_mode) else None
        per_coin = sb.per_coin_limit(now)
        for sig in sigs:
            log_id = await self._log_signal(sig)
            if sig.symbol in self._retest_orders:
                await self._mark_skipped(log_id, "retest_order_pending")
                continue
            if sig.symbol in open_syms:
                # 28 Oct 2026 (owner): up to per_coin swing trades on one coin, same direction, different strategies
                mine = [(1 if str(getattr(p.side, "value", p.side)) == "long" else -1,
                         sb.spec_of(getattr(p, "signal_type", ""), getattr(p, "timeframe", "")))
                        for p in cstate.positions if p.symbol == sig.symbol]
                why = (sb.coin_refusal(mine, 1 if sig.direction == "long" else -1,
                                       sb.spec_of(sig.signal_type, sig.timeframe), per_coin)
                       if all(getattr(p, "trade_mode", "") == "swing" for p in cstate.positions if p.symbol == sig.symbol)
                       else "already_open_in_symbol")
                if why:
                    # Phase 3: allow a single winner-only pyramid add-on if enabled and SL is already at breakeven+
                    pyramid_ok = False
                    if settings.pyramid_winners_enabled:
                        from analysis.risk_presets import can_pyramid_winner
                        st_p = states.get(sig.symbol)
                        cur_p = float(getattr(st_p, "current_price", 0.0) or sig.current_price or 0.0)
                        for p in cstate.positions:
                            if p.symbol == sig.symbol and getattr(p, "trade_mode", "") == "swing":
                                p_side = getattr(p.side, "value", p.side)
                                pkey = f"{sig.symbol}:{p_side}"
                                ok_p, _ = can_pyramid_winner(
                                    p_side, p.entry_price, p.initial_stop_price or p.stop_price,
                                    p.stop_price, cur_p, sig.direction, pkey in self._pyramided_keys,
                                )
                                if ok_p:
                                    pyramid_ok = True
                                    self._pyramided_keys.add(pkey)
                                    setattr(sig, "_pyramid_mult", float(settings.pyramid_add_r or 0.5))
                                    break
                    if not pyramid_ok:
                        await self._mark_skipped(log_id, why)
                        continue
            if sig.symbol in excluded:
                await self._mark_skipped(log_id, "coin_without_edge")
                continue
            reg_row = registry.get(reg_mod.key_of_signal(sig.signal_type, sig.timeframe)) if registry else None
            if reg_row is not None and reg_row.status not in reg_mod.TRADING and not mirror:
                await self._mark_skipped(log_id, f"spec_{reg_row.status}")
                continue
            if mirror:
                # the live book's slot limit, counted over live coins; a coin not on the live list never takes one
                if (sig.symbol.lower() in live_coins and settings.delta_india_max_open
                        and n_live_slots >= settings.delta_india_max_open):
                    await self._mark_skipped(log_id, "book_full_like_live")
                    continue
            elif settings.swing_max_open and n_swing >= settings.swing_max_open:
                await self._mark_skipped(log_id, "swing_book_full")
                continue
            side_word = sig.direction
            same_side = sum(1 for p in cstate.positions
                            if getattr(p, "trade_mode", "") == "swing" and getattr(p.side, "value", p.side) == side_word)
            if settings.swing_max_same_side and same_side >= settings.swing_max_same_side:
                await self._mark_skipped(log_id, f"max_{settings.swing_max_same_side}_{side_word}s_open")
                continue
            if guard_block:                                  # plan L2: account-level losses stop new swing trades
                await self._mark_skipped(log_id, guard_block)
                continue
            if blackout is not None:                         # plan L2: the same news rule the intraday book follows
                if not settings.event_bias_mode:
                    await self._mark_skipped(log_id, "news_blackout")
                    continue
                if news_bias is not None:
                    from analysis.event_bias import allows
                    if not allows(sig.direction, news_bias):
                        await self._mark_skipped(log_id, "against_news_bias")
                        continue
            if settings.swing_max_side_risk_pct and not mirror:   # plan L3/O5: same-side trades are one market bet
                side_risk = sum(open_risk_frac(p) * p.margin * p.leverage
                                for p in cstate.positions
                                if getattr(p, "trade_mode", "") == "swing"
                                and getattr(p.side, "value", p.side) == sig.direction and p.entry_price > 0)
                if equity0 > 0 and side_risk / equity0 + settings.swing_risk_pct > settings.swing_max_side_risk_pct + 1e-9:
                    await self._mark_skipped(log_id, f"side_risk_cap_{settings.swing_max_side_risk_pct * 100:g}pct")
                    continue
            verdict = getattr(sig, "regime", None)
            if settings.swing_regime_filter in ("on", "dynamic") and verdict is None and settings.swing_regime_fail_closed:
                await self._mark_skipped(log_id, "regime_unknown")      # plan L8: no data, no trade
                continue
            if settings.swing_regime_filter in ("on", "dynamic") and verdict is not None and verdict.would_skip:
                await self._mark_skipped(log_id, "regime_" + "_".join(verdict.reasons))
                continue
            st = states.get(sig.symbol)
            price = st.current_price if st is not None and st.current_price > 0 else sig.current_price
            if settings.swing_perp_prices:
                pp = (await self._perp_prices()).get(sig.symbol.upper())
                if pp:
                    price = pp                  # enter on Delta's live perp price when delta_only_mode is on
            from analysis.instruments import is_proxy_signal_symbol
            basis_bps = ((price - sig.current_price) / sig.current_price * 1e4) if sig.current_price > 0 else 0.0
            if (not is_proxy_signal_symbol(sig.symbol)
                    and getattr(settings, "swing_max_basis_pct", 0.0) > 0
                    and abs(basis_bps) / 1e4 > settings.swing_max_basis_pct):
                await self._mark_skipped(log_id, "basis_too_wide")
                continue
            side = 1 if sig.direction == "long" else -1
            # Rebase stop/target by % distance from Binance signal onto Delta's live execution price
            stop_frac_sig = abs(sig.current_price - sig.stop_loss) / sig.current_price if sig.current_price > 0 else 0.0
            dist = price * stop_frac_sig if stop_frac_sig > 0 else abs(sig.current_price - sig.stop_loss)
            stop, target = price - side * dist, price + side * sb.REWARD_RISK * dist
            equity = cstate.wallet + sum(p.margin for p in cstate.positions)
            trusted = reg_row is not None and reg_row.status == "trusted"
            risk = settings.delta_india_risk_pct if mirror else sb.risk_for(sig.signal_type, sig.timeframe, dd, streak,
                                                                             trusted)
            if verdict is not None and getattr(verdict, "risk_mult", 1.0) != 1.0:
                risk = max(min(settings.swing_risk_min, risk), risk * verdict.risk_mult)
            if getattr(sig, "_pyramid_mult", None):
                risk *= float(sig._pyramid_mult)
            if settings.swing_conviction_sizing and not mirror:
                mi = getattr(self, "market_intel", None)
                mult, _conv_why = sb.conviction_multiplier(
                    sig.direction, mi.latest if mi is not None else None,
                    float(getattr(sig, "sentiment_score", 0.0) or 0.0),
                )
                risk = max(min(settings.swing_risk_min, settings.swing_risk_pct), min(settings.swing_risk_pct * 1.25, risk * mult))
            usdt_inr = pcfg.usdt_inr
            if mirror:
                from execution.delta_book import MIN_STOP_FRAC, leverage_for, liquidation_distance
                stop_frac = abs(price - stop) / price if price > 0 else 0.0
                if stop_frac < MIN_STOP_FRAC:                # the live book's own refusals, in the same order
                    await self._mark_skipped(log_id, "stop_too_close")
                    continue
                if liquidation_distance(leverage_for(stop_frac, settings.delta_india_min_leverage)) < stop_frac * 1.2:
                    await self._mark_skipped(log_id, "stop_too_wide_for_leverage")
                    continue
                usdt_inr = self._delta_usd_inr()
            # live sizes on the stop distance alone (fees come on top), so paper does too when it copies live
            sized = sb.size(equity, cstate.wallet, risk, price, stop, 0.0 if mirror else stop_out_costs(sig.symbol, cfg),
                            settings.swing_max_leverage, 0.0 if mirror else settings.swing_max_margin_frac,
                            min_leverage=settings.delta_india_min_leverage)     # same leverage rule as live
            if sized is None:
                await self._mark_skipped(log_id, "no_free_margin")
                continue
            margin, leverage = sized
            spec = spec_for(sig.symbol)
            rules = bfilters.rules_for(sig.symbol) if (settings.swing_binance_rules and not mirror) else None
            lot_step = rules.step if rules is not None else spec.lot_step
            if mirror:
                import math

                from analysis.instruments import delta_contract_for
                lot_step = delta_contract_for(sig.symbol) or spec.lot_step     # whole Delta contracts, like live
                if lot_step > 0:
                    one_inr = lot_step * price * usdt_inr                       # one contract, in rupees
                    # live rounds DOWN to whole contracts (the paper position rounds to nearest, which turned 0.65 of a
                    # contract into 1 and risked 1.5x the intended amount - 18 Oct 2026 review)
                    n = math.floor(margin * leverage / one_inr + 1e-9)
                    if (n < 1 and settings.delta_india_round_up_risk_pct > 0
                            and one_inr * abs(price - stop) / price <= equity * settings.delta_india_round_up_risk_pct):
                        n = 1                                                   # the live round-up to one contract
                    if n < 1:
                        await self._mark_skipped(log_id, "below_one_contract")
                        continue
                    why = await self._live_book_guard(sig.symbol, side, n, abs(price - stop) / price, live_coins)
                    if why:                                                     # live would refuse it: so does paper
                        await self._mark_skipped(log_id, why)
                        continue
                    margin = n * one_inr / leverage
                    if margin > cstate.wallet * 0.9:
                        await self._mark_skipped(log_id, "no_free_margin")
                        continue
            if rules is not None:
                qty = bfilters.round_qty(sig.symbol, margin * leverage / (pcfg.usdt_inr * price))   # margin is INR
                why = bfilters.check_order(sig.symbol, qty, price)
                if why:
                    # Phase 3: allow a single winner-only pyramid add-on if enabled and SL is already at breakeven+
                    pyramid_ok = False
                    if settings.pyramid_winners_enabled:
                        from analysis.risk_presets import can_pyramid_winner
                        st_p = states.get(sig.symbol)
                        cur_p = float(getattr(st_p, "current_price", 0.0) or sig.current_price or 0.0)
                        for p in cstate.positions:
                            if p.symbol == sig.symbol and getattr(p, "trade_mode", "") == "swing":
                                p_side = getattr(p.side, "value", p.side)
                                pkey = f"{sig.symbol}:{p_side}"
                                ok_p, _ = can_pyramid_winner(
                                    p_side, p.entry_price, p.initial_stop_price or p.stop_price,
                                    p.stop_price, cur_p, sig.direction, pkey in self._pyramided_keys,
                                )
                                if ok_p:
                                    pyramid_ok = True
                                    self._pyramided_keys.add(pkey)
                                    setattr(sig, "_pyramid_mult", float(settings.pyramid_add_r or 0.5))
                                    break
                    if not pyramid_ok:
                        await self._mark_skipped(log_id, why)
                        continue
            if settings.swing_retest_entry_pct > 0:
                from analysis.smart_entry import RetestOrder, compute_retest_limit
                entry_limit = compute_retest_limit(side, price, stop, settings.swing_retest_entry_pct)
                ttl_min = max(15, int(settings.swing_retest_ttl_minutes or 120))
                self._retest_orders[sig.symbol] = RetestOrder(
                    symbol=sig.symbol, side=side, signal_type=sig.signal_type, timeframe=sig.timeframe,
                    confidence=sig.confidence, signal_price=price, entry_limit=entry_limit,
                    stop_price=stop, target_price=target, margin=margin, leverage=leverage,
                    usdt_inr=usdt_inr, lot_step=lot_step, basis_bps=basis_bps, risk=risk,
                    created_at=now, expires_at=now + timedelta(minutes=ttl_min),
                    rating=getattr(sig, "rating", None),
                    verdict_tag=(f"{verdict.tag()} ({settings.swing_regime_filter})" if verdict is not None else ""),
                    bar_close_price=float(getattr(sig, "bar_close_price", 0.0) or 0.0),
                    bar_close_ms=int(getattr(sig, "bar_close_ms", 0) or 0),
                    log_id=log_id,
                    risk_reason=sb.risk_reason(sig.signal_type, sig.timeframe, dd, streak, trusted),
                    mirror=mirror,
                )
                log.info("swing_retest_queued", symbol=sig.symbol, side=sig.direction,
                         signal_price=round(price, 6), entry_limit=round(entry_limit, 6), ttl_min=ttl_min)
                continue
            pos = open_position(
                symbol=sig.symbol, side=Side.LONG if side > 0 else Side.SHORT, entry_price=price,
                margin=margin, leverage=leverage, fees=fees_for(sig.symbol),
                stop_pct_of_margin=cfg.stop_pct_of_margin, reward_risk=sb.REWARD_RISK,
                stop_price=stop, target_price=target, opened_at=now, signal_type=sig.signal_type,
                timeframe=sig.timeframe, confidence=sig.confidence,
                expires_at=now + timedelta(minutes=settings.swing_hold_minutes),
                usdt_inr=usdt_inr, lot_step=lot_step, slippage=cfg.slippage, trade_mode="swing")
            if pos.coin_qty <= 0:
                await self._mark_skipped(log_id, "below_one_contract" if mirror else "below_one_lot")
                continue
            cstate.wallet -= pos.margin
            row = await repo.open_position_atomic(cycle.id, pos, cstate.wallet)
            risk_pct = abs(price - stop) / price * 100
            sf_txt = ""
            if getattr(sig, "bar_close_price", None):
                sf_bps, late_min = sb.shortfall(side, pos.entry_price, sig.bar_close_price, sig.bar_close_ms,
                                                int(now.timestamp() * 1000))
                sf_txt = f" · shortfall={sf_bps:+.1f}bps late={late_min:.0f}m vs the backtest fill at the bar close"
            await repo.add_trade_events([_event(
                pos, cycle.id, now, "opened", "entry", new=f"{price:.6g}",
                note=(f"SWING {sig.timeframe} {pos.side.value} {sig.signal_type} · stop {stop:.6g} ({risk_pct:.2f}% away, 3xATR {sig.timeframe}) · "
                      f"target {target:.6g} (3R) · {leverage:.1f}x · margin {pos.margin:.0f} · "
                      f"binance_sig={sig.current_price:.6g} delta_exec={price:.6g} basis={basis_bps:+.1f}bps · "
                      + (f"risking {risk * 100:.2f}% of the wallet (same rules as the live Delta book) · " if mirror else
                         f"risking {risk * 100:.2f}% of the wallet ({sb.risk_reason(sig.signal_type, sig.timeframe, dd, streak, trusted)}; "
                         f"range {settings.swing_risk_min * 100:g}-{settings.swing_risk_pct * 100:g}%) · ")
                      + "closes only at stop, target or after 7 days" + sf_txt
                      + (f" · signal rating {sig.rating['grade']} (backtest {sig.rating['expected_r']:+.2f}R)"
                         if getattr(sig, "rating", None) else "")
                      + (f" · {verdict.tag()} ({settings.swing_regime_filter})" if verdict is not None else "")))])
            cstate.position_ids[len(cstate.positions)] = row.id
            cstate.positions.append(pos)
            open_syms.add(sig.symbol)
            n_swing += 1
            if reg_row is not None and reg_row.live_from is None:     # first trade of this exact code + params
                try:
                    async with AsyncSessionFactory() as session:
                        await reg_mod.stamp_live_from(session, reg_row.spec_key, now)
                    reg_row.live_from = now.replace(tzinfo=None)
                except Exception as e:  # noqa: BLE001
                    log.warning("live_from_not_stamped", spec=reg_row.spec_key, error=str(e)[:120])
            log.info("swing_trade_opened", symbol=pos.symbol, side=pos.side.value, strategy=sig.signal_type,
                     margin=round(pos.margin, 2), leverage=round(leverage, 2), risk_pct=round(risk * 100, 2))
            if pcfg.alert_telegram:
                arrow = "LONG 🟢" if side > 0 else "SHORT 🔴"
                await self.notifier.send_text(
                    f"📝 <b>Swing Trade Opened</b> ({sig.signal_type.replace('swing_', '')})\n"
                    f"<b>{pos.symbol.upper()}</b> · {arrow}\n"
                    f"Entry <b>${price:,.4f}</b> · Stop <b>${stop:,.4f}</b> · "
                    + f"Target <b>${target:,.4f}</b>"
                    + (f" (moves out from {settings.swing_target_chase_after_r:g}R)"
                       if settings.swing_target_chase_after_r > 0 else "")
                    + (f" · past {settings.swing_trail_after_r:g}R the stop trails {settings.swing_trail_r:g}R behind"
                       if settings.swing_trail_after_r > 0 else "") + "\n"
                    + f"Risk {risk * 100:.2f}% of wallet · {leverage:.1f}x · closes at stop, target or 7 days"
                    + (f"\nSignal rating <b>{sig.rating['grade']}</b> (backtest {sig.rating['expected_r']:+.2f}R)"
                       if getattr(sig, "rating", None) else ""),
                    parse_mode=ParseMode.HTML)
            # Delta India mirror (shadow by default — no real order unless both live gates are on)
            live_ok = False
            try:
                live_ok = await self._mirror_delta_india(pos.symbol, pos.side.value, price, stop, target,
                                                         sig.signal_type, usdt_inr=pcfg.usdt_inr,
                                                         timeframe=getattr(sig, "timeframe", "") or "")
            except Exception as e:  # noqa: BLE001
                log.warning("delta_india_mirror_failed", symbol=pos.symbol, error=str(e)[:160])

    async def _tick_grid_sleeve(self, now, states) -> None:
        """Phase 2: tick bounded futures grid on configured low-ADX chop symbols."""
        perp_map = await self._perp_prices() if settings.swing_perp_prices else {}
        syms = [s.strip().lower() for s in (settings.swing_grid_symbols or "").split(",") if s.strip()]
        for sym in syms:
            st = states.get(sym)
            px = float(perp_map.get(sym.upper()) or (st.current_price if st is not None else 0.0) or 0.0)
            reg = self._regime_now.get(sym) or self._regime_now.get(sym.upper())
            adx = getattr(reg, "coin_adx", None) if reg is not None else None
            ev = self.grid_sleeve.tick(
                sym, px, adx, now,
                adx_max=settings.swing_grid_adx_max,
                band_pct=settings.swing_grid_band_pct,
                outer_stop_pct=settings.swing_grid_outer_stop_pct,
                alloc_inr=settings.swing_grid_alloc_inr,
            )
            if ev is not None:
                log.info("grid_sleeve_event", **ev)
            if settings.trade_notes_enabled:           # AI plan step 7: written after the order, in its own task
                from analysis.trade_notes import open_facts
                facts = open_facts(pos, sig.signal_type, sig.timeframe, risk, verdict, getattr(sig, "rating", None),
                                   live=live_ok)
                asyncio.create_task(self._post_trade_note(pos, cycle.id, facts, pcfg.alert_telegram))
            n_live_slots = self._live_slots_used(cstate.positions, live_coins)     # after live took it (or not)

    async def _process_retest_orders(self, cstate, cycle, cfg, now, pcfg, repo, states) -> None:
        """Fill or expire pending SmartTrade Limit-on-Retest swing entries."""
        if not self._retest_orders:
            return
        from analysis import swing_book as sb
        from analysis.paper_cycle import fees_for
        from analysis.paper_trading import NO_SLIPPAGE, Side, open_position
        from analysis.smart_entry import should_expire_retest, should_fill_retest

        perp_map = await self._perp_prices() if settings.swing_perp_prices else {}
        open_syms = {p.symbol for p in cstate.positions}
        for sym, order in list(self._retest_orders.items()):
            if sym in open_syms:
                self._retest_orders.pop(sym, None)
                continue
            st = states.get(sym)
            cur = float(perp_map.get(sym.upper()) or (st.current_price if st is not None else 0.0) or 0.0)
            exp_reason = should_expire_retest(order, cur, now)
            if exp_reason:
                self._retest_orders.pop(sym, None)
                if order.log_id:
                    await self._mark_skipped(order.log_id, exp_reason)
                log.info("swing_retest_expired", symbol=sym, reason=exp_reason, price=cur, limit=order.entry_limit)
                continue
            if not should_fill_retest(order, cur):
                continue
            if order.margin > cstate.wallet * 0.9:
                self._retest_orders.pop(sym, None)
                if order.log_id:
                    await self._mark_skipped(order.log_id, "no_free_margin")
                continue
            pos = open_position(
                symbol=order.symbol, side=Side.LONG if order.side > 0 else Side.SHORT,
                entry_price=order.entry_limit, margin=order.margin, leverage=order.leverage,
                fees=fees_for(order.symbol), stop_pct_of_margin=cfg.stop_pct_of_margin,
                reward_risk=sb.REWARD_RISK, stop_price=order.stop_price, target_price=order.target_price,
                opened_at=now, signal_type=order.signal_type, timeframe=order.timeframe,
                confidence=order.confidence, expires_at=now + timedelta(minutes=settings.swing_hold_minutes),
                usdt_inr=order.usdt_inr, lot_step=order.lot_step, slippage=NO_SLIPPAGE, trade_mode="swing",
            )
            self._retest_orders.pop(sym, None)
            if pos.coin_qty <= 0:
                if order.log_id:
                    await self._mark_skipped(order.log_id, "below_one_lot")
                continue
            cstate.wallet -= pos.margin
            row = await repo.open_position_atomic(cycle.id, pos, cstate.wallet)
            await repo.add_trade_events([_event(
                pos, cycle.id, now, "opened", "retest_limit", new=f"{order.entry_limit:.6g}",
                note=(f"SWING LIMIT-ON-RETEST {order.timeframe} {pos.side.value} {order.signal_type} · "
                      f"filled at {order.entry_limit:.6g} (signal {order.signal_price:.6g}) · "
                      f"stop {order.stop_price:.6g} · target {order.target_price:.6g} · {order.leverage:.1f}x")
            )])
            cstate.position_ids[len(cstate.positions)] = row.id
            cstate.positions.append(pos)
            open_syms.add(sym)
            log.info("swing_retest_filled", symbol=sym, side=pos.side.value,
                     limit=order.entry_limit, signal=order.signal_price)
            if pcfg.alert_telegram:
                arrow = "LONG 🟢" if order.side > 0 else "SHORT 🔴"
                await self.notifier.send_text(
                    f"🎯 <b>Swing Retest Limit Filled</b> ({order.signal_type.replace('swing_', '')})\n"
                    f"<b>{pos.symbol.upper()}</b> · {arrow}\n"
                    f"Fill <b>${order.entry_limit:,.4f}</b> (signal ${order.signal_price:,.4f}) · "
                    f"Stop <b>${order.stop_price:,.4f}</b> · Target <b>${order.target_price:,.4f}</b>",
                    parse_mode=ParseMode.HTML,
                )
            try:
                await self._mirror_delta_india(
                    pos.symbol, pos.side.value, order.entry_limit, order.stop_price, order.target_price,
                    order.signal_type, usdt_inr=pcfg.usdt_inr, timeframe=order.timeframe,
                )
            except Exception as e:  # noqa: BLE001
                log.warning("delta_india_mirror_failed", symbol=pos.symbol, error=str(e)[:160])

    async def _tick_grid_sleeve(self, now, states) -> None:
        """Phase 2: tick bounded futures grid on configured low-ADX chop symbols."""
        perp_map = await self._perp_prices() if settings.swing_perp_prices else {}
        syms = [s.strip().lower() for s in (settings.swing_grid_symbols or "").split(",") if s.strip()]
        for sym in syms:
            st = states.get(sym)
            px = float(perp_map.get(sym.upper()) or (st.current_price if st is not None else 0.0) or 0.0)
            reg = self._regime_now.get(sym) or self._regime_now.get(sym.upper())
            adx = getattr(reg, "coin_adx", None) if reg is not None else None
            ev = self.grid_sleeve.tick(
                sym, px, adx, now,
                adx_max=settings.swing_grid_adx_max,
                band_pct=settings.swing_grid_band_pct,
                outer_stop_pct=settings.swing_grid_outer_stop_pct,
                alloc_inr=settings.swing_grid_alloc_inr,
            )
            if ev is not None:
                log.info("grid_sleeve_event", **ev)

    @staticmethod
    def _delta_targets() -> list[str]:
        """Which Delta books get every paper swing event, real money first. The demo (testnet) keeps running next to
        live when delta_testnet_mirror is on (owner, 18 Oct 2026: keep paper and demo going alongside live)."""
        mode = (settings.delta_india_mode or "off").lower()
        targets = [mode] if mode in ("live", "shadow") else []
        if mode == "testnet" or (settings.delta_testnet_mirror and mode != "off"):
            targets.append("testnet")
        return targets

    async def _delta_call(self, method: str, *args, usdt_inr: float = 83.0):
        """Run one DeltaBook method on every active target (live first, then the demo). Returns the first target's
        result. Never raises: a Delta problem must not break the paper tick, and one target never blocks another."""
        out = None
        for i, target in enumerate(self._delta_targets()):
            r = await self._delta_call_one(target, method, *args, usdt_inr=usdt_inr)
            if i == 0:
                out = r
        return out

    async def _delta_call_one(self, target: str, method: str, *args, usdt_inr: float = 83.0):
        """One DeltaBook method on one target: 'live' (real money, both gates), 'shadow' (log only) or 'testnet'
        (the demo account: fake money, real order flow). None when that target has no key. Never raises."""
        testnet = target == "testnet"
        if target == "live" and method == "on_paper_open" and args:
            allowed = {x.strip().upper() for x in (settings.delta_live_coins or "").split(",") if x.strip()}
            if str(args[0]).upper() not in allowed:
                log.info("delta_live_coin_not_allowed", symbol=args[0], note="paper + demo only")
                return None
        k_obj = settings.delta_india_testnet_api_key if testnet else settings.delta_india_api_key
        s_obj = settings.delta_india_testnet_api_secret if testnet else settings.delta_india_api_secret
        key = k_obj.get_secret_value() if k_obj else ""
        secret = s_obj.get_secret_value() if s_obj else ""
        if target not in ("live", "shadow", "testnet") or not key or not secret:
            return None
        try:
            from pathlib import Path

            import httpx

            from execution.delta_book import SHADOW_PATH, STATE_PATH, DeltaBook
            from execution.delta_india import USER_AGENT, DeltaIndia
            base = (settings.delta_india_testnet_url if testnet
                    else settings.delta_india_base_url or "https://api.india.delta.exchange")
            async with httpx.AsyncClient(timeout=15, headers={"User-Agent": USER_AGENT}) as http:
                client = DeltaIndia(key, secret, base_url=base, client=http)
                book = DeltaBook(client, mode="live" if testnet else target,
                                 live_orders=True if testnet else bool(settings.delta_india_live_orders),
                                 risk_pct=float(settings.delta_testnet_risk_pct if testnet else settings.delta_india_risk_pct),
                                 max_open=int(settings.delta_testnet_max_open if testnet else settings.delta_india_max_open),
                                 usd_inr=float(settings.delta_india_usd_inr or usdt_inr or 85.0),
                                 # the kill switch is for real money; the demo keeps testing
                                 kill_switch=False if testnet else bool(settings.delta_india_kill_switch),
                                 backstop_r=float(settings.delta_india_backstop_r),
                                 daily_loss_pct=float(settings.delta_india_daily_loss_pct),
                                 min_wallet_inr=0.0 if testnet else float(settings.delta_india_min_wallet_inr),
                                 min_leverage=int(settings.delta_india_min_leverage),
                                 round_up_risk_pct=float(settings.delta_india_round_up_risk_pct),
                                 entry_guard=not testnet,      # the demo book's prices drift; real money only
                                 max_spread_pct=float(settings.delta_india_max_spread_pct),
                                 max_slip_r=float(settings.delta_india_max_slippage_r),
                                 floor_frac=0.0 if testnet else float(settings.delta_india_floor_frac),
                                 capital_base_inr=0.0 if testnet else float(settings.delta_india_capital_base_inr or 0),
                                 capital_since="" if testnet else (settings.delta_india_capital_since or ""),
                                 rules_from_inr=0.0 if testnet else float(settings.delta_india_rules_from_inr or 0),
                                 kill_after_trades=int(settings.delta_india_kill_after_trades),
                                 withdraw_share=float(settings.delta_india_withdraw_share),
                                 kill_ack=settings.delta_india_kill_rule_ack or "",
                                 shadow_path=Path("data/delta_testnet.jsonl") if testnet else SHADOW_PATH,
                                 state_path=Path("data/delta_testnet_state.json") if testnet else STATE_PATH)
                out = await getattr(book, method)(*args)
                if getattr(book, "rate_seen", False):
                    self._delta_rate = book.usd_inr        # Delta's own conversion, for paper trades that copy live
                return out
        except Exception as e:  # noqa: BLE001
            log.warning("delta_india_call_failed", target=target, method=method, error=str(e)[:160])
            return None

    async def _delta_reconcile_job(self) -> None:
        """Every few minutes: each Delta book's positions vs ours; alert on anything Delta closed itself."""
        fails = getattr(self, "_delta_read_fails", {})
        streaks = getattr(self, "_delta_outage_streak", {})
        seen: dict = {}
        new_streaks: dict[str, int] = {}
        for target in self._delta_targets():
            events = await self._delta_call_one(target, "reconcile") or []
            label = "Delta India LIVE ₹" if target == "live" else "Delta DEMO" if target == "testnet" else "Delta shadow"
            err_events = [e for e in events if e.get("event") in ("reconcile_error", "stop_check_error")]
            for e in events:
                if e.get("event") in ("reconcile_error", "stop_check_error"):
                    k = (target, e.get("delta_symbol"))
                    seen[k] = fails.get(k, 0) + 1
            if err_events:
                streak = streaks.get(target, 0) + 1
                new_streaks[target] = streak
                syms = ", ".join(dict.fromkeys(str(e.get("delta_symbol") or "?") for e in err_events))
                sample_err = str(err_events[0].get("error") or "unknown")[:140]
                sev = "🚨 [SEV-1 CRITICAL]" if streak >= 3 else "⚠️ [SEV-2]"
                try:
                    await self.notifier.send_text(
                        f"{sev} {label} API error ({streak}x in a row) across {len(err_events)} check(s) [{syms}]: "
                        f"{sample_err} — exchange stops remain active"
                    )
                except Exception:  # noqa: BLE001
                    pass
            elif streaks.get(target, 0) > 0:
                try:
                    await self.notifier.send_text(f"✅ [RECOVERED] {label} API reconcile healthy again")
                except Exception:  # noqa: BLE001
                    pass
            for e in events:
                log.warning("delta_reconcile", target=target, **{k: v for k, v in e.items() if k != "event"},
                            kind=e.get("event"))
                if e.get("event") in ("reconcile_error", "stop_check_error"):
                    continue
                if e.get("event") in ("kill_rule_tripped", "kill_rule_cleared", "profit_withdrawal_due",
                                      "profit_withdrawn", "capital_rules_mode"):
                    from execution.capital_rules import alert_text as rules_text
                    try:
                        await self.notifier.send_text(rules_text(e))
                    except Exception:  # noqa: BLE001
                        pass
                    continue
                if e.get("event") == "floor_updated":
                    flows = ", ".join(f"{f['type']} ₹{f['inr']:+,.2f}" for f in e.get("new_flows") or [])
                    try:
                        await self.notifier.send_text(
                            f"🧱 Delta LIVE floor now ₹{e['floor_inr']:,.2f} ({settings.delta_india_floor_frac:.0%} of "
                            f"₹{e['net_deposits_inr']:,.2f} put in{'; ' + flows if flows else ''}). Was ₹{e['was_inr']:,.2f}. "
                            "No new orders below it; open trades keep their stops.")
                    except Exception:  # noqa: BLE001
                        pass
                    continue
                try:
                    await self.notifier.send_text(f"⚖️ {label} reconcile: {e.get('event')} {e.get('delta_symbol')} "
                                                  + ", ".join(f"{k}={v}" for k, v in e.items()
                                                              if k not in ("event", "delta_symbol")))
                except Exception:  # noqa: BLE001
                    pass
        self._delta_read_fails = seen
        self._delta_outage_streak = new_streaks

    _BRACKET_OPEN = "data/bracket_book.json"
    _BRACKET_CLOSED = "data/bracket_trades.jsonl"

    async def _bracket_paper_job(self, now: datetime | None = None) -> dict:
        """Channel-style bracket on every new signal, paper research only (analysis/bracket_book.py; owner 21 Oct 2026:
        "add this types of trading in paper for now, let's review it for 2-5 days"). Opens one virtual trade per new
        logged signal (the pick, its mirror, swing), then walks each open one forward on closed 1m bars - in-memory
        candles, or one Delta/Binance fetch per coin when memory has a hole (after a restart). Closed trades go to
        data/bracket_trades.jsonl. Nothing here places an order or touches the paper wallet."""
        if not settings.bracket_paper_enabled:
            return {}
        from analysis import bracket_book as bb
        now = (now or datetime.now(UTC)).replace(tzinfo=None)
        path = Path(self._BRACKET_OPEN)
        try:
            book = json.loads(path.read_text())
        except (OSError, ValueError):
            book = {"last_id": None, "open": [], "started": now.isoformat(), "roles_v": 2}
        async with AsyncSessionFactory() as session:
            repo = Repository(session)
            if book["last_id"] is None:                  # first run: start from the newest signal, not history
                latest = await repo.crypto_signals_between(2, limit=1, include_suppressed=True)
                book["last_id"] = latest[0].id if latest else 0
                new = []
            else:
                new = await repo.crypto_signals_after(book["last_id"])
            if book.get("roles_v", 1) < 2:
                await self._bracket_fix_roles(book, repo)
        btc_state = await self.crypto_store.get("btcusdt") if hasattr(self.crypto_store, "get") else None
        btc_24h = getattr(btc_state, "price_change_24h_pct", None) if btc_state is not None else None
        for r in new:
            book["last_id"] = max(book["last_id"], r.id)
            if r.suppressed_by or not r.current_price or r.current_price <= 0:
                continue
            if (getattr(r, "review_round", 0) or 0) > 0:      # a re-review of a candidate already in the book
                continue
            role = bb.role_of(getattr(r, "candidate_role", ""))
            side = 1 if r.direction == "long" else -1
            for v in bb.VARIANTS:                          # the same signal under each bracket variation
                book["open"].append(bb.open_trade(
                    r.id, r.symbol, side, r.signal_type, role,
                    "swing" if getattr(r, "trade_mode", "") == "swing" else "intraday",
                    r.timestamp, r.current_price, r.confidence or 0.0,
                    labels={"btc": bb.btc_label(side, btc_24h)},
                    pair=(getattr(r, "mirror_of_log_id", 0) or None) if role == "mirror" else None, variant=v))
        states = {st.symbol: st for st in await self.crypto_store.get_all()}
        hour = now.replace(minute=0, second=0, microsecond=0).isoformat()
        if settings.bracket_levels_enabled and book.get("level_hour") != hour and now.minute >= 2:
            book["level_hour"] = hour                       # once per closed 1h bar
            try:
                await self._bracket_level_scan(book, now, states)
            except Exception as e:  # noqa: BLE001 - the scan must never stop the book
                log.warning("bracket_level_scan_failed", error=str(e)[:160])
        fetched: dict[str, list] = {}
        still, closed = [], []
        for tr in book["open"]:
            sym = tr["symbol"].lower()
            last = datetime.fromisoformat(tr["last_ts"])
            st = states.get(sym)
            mem = [c for c in ((st.candles_1m if st else None) or []) if getattr(c, "is_closed", True)]
            first = min((c.timestamp.replace(tzinfo=None) if c.timestamp.tzinfo else c.timestamp for c in mem),
                        default=None)
            bars = mem
            if first is None or first > last + timedelta(minutes=2):          # a hole: fetch once per coin
                if sym not in fetched:
                    oldest = min(datetime.fromisoformat(t["last_ts"]) for t in book["open"]
                                 if t["symbol"].lower() == sym)
                    fetched[sym] = await self._signal_bars(sym, oldest, now)
                bars = fetched[sym]
            if not bars and now - last > timedelta(hours=24):
                tr.update(status="closed", exit="no data")
                closed.append(tr)
                continue
            bb.advance(tr, bars)
            (closed if tr["status"] == "closed" else still).append(tr)
        book["open"] = still
        if closed:
            with open(self._BRACKET_CLOSED, "a") as fh:
                for tr in closed:
                    fh.write(json.dumps(tr) + "\n")
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(book))
        tmp.replace(path)
        return {"new": len(new), "open": len(still), "closed": len(closed)}

    async def _bracket_fix_roles(self, book: dict, repo) -> None:
        """One-off (22 Oct 2026): trades opened before roles came from bracket_book.role_of called the engine's
        held-back counter-trend shorts ("mirror_shadow") mirrors, had no link from a mirror to its pick, and took a
        re-review row as a second trade. Relabel the open book and the closed file from the signal log; the old closed
        file is kept next to it as .bak-roles."""
        from analysis import bracket_book as bb
        closed_path = Path(self._BRACKET_CLOSED)
        try:
            closed = [json.loads(ln) for ln in closed_path.read_text().splitlines() if ln.strip()]
        except (OSError, ValueError):
            closed = []
        rows = book["open"] + closed
        roles = await repo.crypto_signal_roles([int(t["id"]) for t in rows if t.get("source") != "levels"
                                                and str(t.get("id", "")).isdigit()])

        def fix(t) -> bool:
            info = roles.get(int(t["id"])) if str(t.get("id", "")).isdigit() else None
            if info is None:
                return True
            cand, mirror_of, rnd = info
            if rnd > 0:
                return False
            t["role"] = bb.role_of(cand)
            t["pair"] = (mirror_of or None) if t["role"] == "mirror" else None
            return True
        book["open"] = [t for t in book["open"] if fix(t)]
        kept = [t for t in closed if fix(t)]
        if closed:
            closed_path.with_name(closed_path.name + ".bak-roles").write_text(closed_path.read_text())
            tmp = closed_path.with_suffix(".tmp")
            tmp.write_text("".join(json.dumps(t) + "\n" for t in kept))
            tmp.replace(closed_path)
        book["roles_v"] = 2
        log.info("bracket_roles_fixed", open=len(book["open"]), closed=len(kept), dropped=len(closed) - len(kept))

    _CAND_OPEN = "data/candidate_book.json"
    _CAND_CLOSED = "data/candidate_trades.jsonl"
    _IMPULSE_LOG = "data/impulse_events.jsonl"

    async def _impulse_klines(self, client, symbol: str, interval: str, limit: int) -> list[tuple]:
        """Closed Binance futures bars (open_ms, o, h, l, c, volume), oldest first; the forming bar is dropped."""
        r = await client.get("https://fapi.binance.com/fapi/v1/klines",
                             params={"symbol": symbol, "interval": interval, "limit": limit})
        r.raise_for_status()
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        step = {"1m": 60_000, "15m": 900_000}[interval]
        return [(int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5]))
                for k in r.json() if int(k[0]) + step <= now_ms]

    async def _impulse_context(self, now: datetime) -> dict:
        """What the AI gets besides the moves: scheduled releases near now, open world events, the last 2 h of
        headlines that are not noise, and the latest briefing."""
        from analysis.event_calendar import EVENTS_2026
        ctx: dict = {"now": now.strftime("%Y-%m-%d %H:%M")}
        ctx["calendar"] = [f"{e.name} at {e.at:%d %b %H:%M} UTC" for e in EVENTS_2026
                           if abs((e.at - now).total_seconds()) <= 3 * 3600]
        try:
            async with AsyncSessionFactory() as session:
                repo = Repository(session)
                heads = await repo.news_sentiment_since(2, limit=300)
                events = await repo.recent_events(1)
                brief = self.latest_briefing or await repo.latest_briefing()
            ctx["headlines"] = [f"{h.published_at:%H:%M} [{h.source}] {h.headline}" for h in heads
                                if (h.event_type or "noise") != "noise"][:15]
            ctx["events"] = [f"[L{e.level_current}] {e.title}" for e in events if e.status == "active"][:8]
            ctx["briefing"] = getattr(brief, "summary", "") or ""
        except Exception as e:  # noqa: BLE001 - the AI still gets the moves and the calendar
            log.debug("impulse_context_failed", error=str(e)[:120])
        return ctx

    def _impulse_candidates(self, book: dict, cb) -> int:
        """Live moves (data/impulse_events.jsonl, written by _impulse_job) -> paper trades: follow, fade (control) and
        the AI's call (owner 30 Oct 2026). Lines are read once, from the offset kept in the candidates book."""
        from analysis import impulse as im
        try:
            lines = Path(self._IMPULSE_LOG).read_text().splitlines()
        except OSError:
            return 0
        start = int(book.get("impulse_line", 0))
        if start > len(lines):                       # the file was replaced: read it from the top
            start = 0
        n = 0
        for ln in lines[start:]:
            try:
                ev = json.loads(ln)
            except ValueError:
                continue
            imp = im.Impulse(**{k: ev[k] for k in im.Impulse.__dataclass_fields__})
            ts = datetime.fromisoformat(ev["detected"])
            a = ev.get("ai") or {}
            label = f"ai {a.get('call', 'none')} · {a.get('cause_type', '-')}" + (" · btc-led" if (ev.get("breadth") or {}).get("btc_led") else "")
            plans = [("impulse_follow", imp.side), ("impulse_fade", -imp.side)]
            side_ai = im.ai_side(imp.side, a)
            if side_ai:
                plans.append(("impulse_ai", side_ai))
            for track, side in plans:
                stop, target = im.levels(imp, side)
                tr = cb.open_trade(track, f"{imp.symbol}:{imp.at_ms}", imp.symbol, side, imp.price, stop, target,
                                   signal_ts=ts, signal_type="impulse", timeframe="15m", label=label)
                if tr:
                    book["open"].append(tr)
                    n += 1
        book["impulse_line"] = len(lines)
        return n

    async def _news_engine_job(self) -> dict:
        """Collectors → news_documents / calendar → resolver (all default-off)."""
        from scheduler.news_engine_job import run_news_engine_cycle

        return await run_news_engine_cycle()

    async def _impulse_job(self) -> dict:
        """Every minute: the live move detector (analysis/impulse.py; owner 30 Oct 2026, alerts and paper only). Each
        watchlist coin's last 15 minutes against its last 24 h (Binance futures bars, like the lab); a move gets one
        AI read with the live news per minute (all coins together), a Telegram alert, and a line in
        data/impulse_events.jsonl that the candidates book turns into paper trades. Never places an order."""
        if not settings.impulse_enabled:
            return {}
        import httpx

        from analysis import impulse as im
        now = datetime.now(UTC).replace(tzinfo=None)
        symbols = [s.upper() for s in await self.crypto_store.get_symbols()]
        base = getattr(self, "_impulse_base", {})
        self._impulse_base = base
        last_fire = getattr(self, "_impulse_last", {})
        self._impulse_last = last_fire
        found, moves = [], {}
        async with httpx.AsyncClient(timeout=10) as client:
            for sym in symbols:
                data_sym = im.DATA_SYMBOL.get(sym, sym)
                try:
                    b = base.get(sym)
                    if b is None or (now - b[0]).total_seconds() >= 900:
                        k15 = await self._impulse_klines(client, data_sym, "15m", 98)
                        base[sym] = b = (now, im.baseline([x[4] for x in k15[-97:]], [x[5] for x in k15[-96:]]))
                    bars = await self._impulse_klines(client, data_sym, "1m", 18)
                except Exception as e:  # noqa: BLE001 - one coin failing must not stop the rest
                    log.debug("impulse_fetch_failed", symbol=sym, error=str(e)[:100])
                    continue
                if len(bars) >= 16 and bars[-16][4] > 0:
                    moves[sym] = (bars[-1][4] / bars[-16][4] - 1) * 100
                imp = im.detect(sym, bars, b[1])
                if imp is None:
                    continue
                if now.timestamp() - last_fire.get(sym, 0) < im.COOLDOWN_H * 3600:
                    continue
                last_fire[sym] = now.timestamp()
                found.append(imp)
        if not found:
            return {"moves": 0}
        events = []
        for imp in found:
            ev = imp.as_dict()
            ev["breadth"] = im.breadth(moves, imp.side)
            ev["detected"] = now.isoformat()
            events.append(ev)
        summary = ""
        day = now.date()
        if getattr(self, "_impulse_ai_day", None) != day:
            self._impulse_ai_day, self._impulse_ai_calls = day, 0
        from collectors.llm_client import ask_json, chain_for
        if chain_for("briefing") and self._impulse_ai_calls < settings.impulse_ai_daily_cap:
            self._impulse_ai_calls += 1
            ctx = await self._impulse_context(now)
            ctx["breadth"] = events[0]["breadth"]
            try:
                reply = await ask_json("briefing", im.AI_SYSTEM, im.ai_prompt(events, ctx), max_tokens=900,
                                       temperature=0.2, timeout=60.0)
                got = im.parse_ai(reply.data if reply else None, {e["symbol"] for e in events})
                summary = got["summary"]
                for ev in events:
                    ev["ai"] = got["reads"].get(ev["symbol"])
                    ev["ai_model"] = reply.served_by if reply else ""
            except Exception as e:  # noqa: BLE001 - the move is still recorded and scored without the AI
                log.warning("impulse_ai_failed", error=str(e)[:140])
        with open(self._IMPULSE_LOG, "a") as fh:
            for ev in events:
                fh.write(json.dumps(ev) + "\n")
        log.info("impulse_detected", moves=[(e["symbol"], e["move_pct"], (e.get("ai") or {}).get("call")) for e in events],
                 ai_calls_today=self._impulse_ai_calls)
        if settings.impulse_alerts:
            try:
                await self.notifier.send_text(im.alert_text(events, summary), parse_mode=ParseMode.HTML)
            except Exception as e:  # noqa: BLE001
                log.warning("impulse_alert_failed", error=str(e)[:120])
        return {"moves": len(events)}

    async def _candidate_book_job(self, now: datetime | None = None) -> dict:
        """Candidates (analysis/candidate_book.py; owner 26 Oct 2026: paper only, no live change): every swing and
        intraday signal gets virtual trades per track with live-style exits, never copied to Delta and never touching
        the paper wallet. A signal is read once it is 5 minutes old, after the paper book has decided on it (its
        skip_reason labels the swing track). Open trades walk forward on closed 1m bars."""
        if not settings.candidate_book_enabled:
            return {}
        from analysis import bracket_book as bb
        from analysis import candidate_book as cb
        now = (now or datetime.now(UTC)).replace(tzinfo=None)
        path = Path(self._CAND_OPEN)
        try:
            book = json.loads(path.read_text())
        except (OSError, ValueError):
            book = {"last_id": None, "open": [], "started": now.isoformat(), "parents": {}, "btc_days": {}}
        async with AsyncSessionFactory() as session:
            repo = Repository(session)
            if book["last_id"] is None:                  # first run: start from the newest signal, not history
                latest = await repo.crypto_signals_between(2, limit=1, include_suppressed=True)
                book["last_id"] = latest[0].id if latest else 0
                new = []
            else:
                new = await repo.crypto_signals_after(book["last_id"])
        lad, buf, cf = settings.swing_lock_ladder, settings.swing_lock_buffer_r, settings.swing_lock_confirm_min
        opened = 0
        for r in new:
            ts = r.timestamp.replace(tzinfo=None) if r.timestamp.tzinfo else r.timestamp
            if now - ts < timedelta(minutes=5):
                break                                    # the paper book may not have decided yet: next run
            book["last_id"] = r.id
            if r.suppressed_by or (getattr(r, "review_round", 0) or 0) > 0 or not r.current_price:
                continue
            side = 1 if r.direction == "long" else -1
            role = bb.role_of(getattr(r, "candidate_role", ""))
            mode = getattr(r, "trade_mode", "") or "intraday"
            args = dict(signal_ts=r.timestamp, signal_type=r.signal_type, timeframe=r.timeframe or "", ladder=lad,
                        buffer_r=buf, confirm_min=cf)
            plans = []
            if mode == "swing" and role == "primary" and (r.skip_reason or "") == "paper_candidate_only":
                plans = [("swing_2h", side, r.stop_loss, r.target_price, r.timeframe or ""),
                         ("swing_2h_mirror", -side, 2 * r.current_price - r.stop_loss,
                          2 * r.current_price - r.target_price, r.timeframe or "")]
            elif mode == "swing" and role == "primary":
                label = (r.skip_reason or "taken").split(":")[0][:40]
                plans = [("swing", side, r.stop_loss, r.target_price, label),
                         ("swing_ratchet", side, r.stop_loss, r.target_price, label),
                         ("swing_mirror", -side, 2 * r.current_price - r.stop_loss,
                          2 * r.current_price - r.target_price, label)]
                # the flip (owner 6 Nov 2026, paper only): this signal is against a losing swing trade on the coin
                for old in cb.flip_candidates(book["open"], r.symbol, side, r.current_price):
                    cb.mark_flip(old, r.current_price, r.timestamp, r.id)
                    tr = cb.open_trade("swing_flip", f"{r.id}~{old['sig_id']}", r.symbol, side, r.current_price,
                                       r.stop_loss or 0.0, r.target_price or 0.0, label=old["id"], **args)
                    if tr:
                        book["open"].append(tr)
                        opened += 1
            elif mode == "intraday":
                if role == "primary":
                    plans = [("intraday_pick", side, r.stop_loss, r.target_price, "")]
                elif role == "counter_trend":
                    plans = [("counter_trend", side, r.stop_loss, r.target_price, "")]
                else:
                    parent = book["parents"].get(str(getattr(r, "mirror_of_log_id", 0) or 0))
                    plans = [("counter_trend_mirror" if parent == "counter_trend" else "intraday_mirror", side,
                              r.stop_loss, r.target_price, "")]
                if role != "mirror":
                    book["parents"][str(r.id)] = plans[0][0]
            for track, sd, stop, target, label in plans:
                tr = cb.open_trade(track, r.id, r.symbol, sd, r.current_price, stop or 0.0, target or 0.0,
                                   label=label, **args)
                if tr:
                    book["open"].append(tr)
                    opened += 1
        opened += self._impulse_candidates(book, cb)
        if len(book["parents"]) > 5000:                 # mirrors follow their pick within seconds: keep it small
            book["parents"] = dict(list(book["parents"].items())[-2000:])
        states = {st.symbol: st for st in await self.crypto_store.get_all()}
        btc = states.get("btcusdt")
        if btc is not None and getattr(btc, "current_price", 0):
            d = book["btc_days"].setdefault(now.strftime("%Y-%m-%d"), [btc.current_price, btc.current_price])
            d[1] = btc.current_price
        fetched: dict[str, list] = {}
        still, closed = [], []
        for tr in book["open"]:
            sym = tr["symbol"].lower()
            last = datetime.fromisoformat(tr["last_ts"])
            st = states.get(sym)
            mem = [c for c in ((st.candles_1m if st else None) or []) if getattr(c, "is_closed", True)]
            first = min((c.timestamp.replace(tzinfo=None) if c.timestamp.tzinfo else c.timestamp for c in mem),
                        default=None)
            bars = mem
            if first is None or first > last + timedelta(minutes=2):          # a hole: fetch once per coin
                if sym not in fetched:
                    oldest = min(datetime.fromisoformat(t["last_ts"]) for t in book["open"]
                                 if t["symbol"].lower() == sym)
                    fetched[sym] = await self._signal_bars(sym, oldest, now)
                bars = fetched[sym]
            if not bars and now - last > timedelta(hours=24):
                tr.update(status="closed", exit="no data")
                closed.append(tr)
                continue
            cb.advance(tr, bars)
            (closed if tr["status"] == "closed" else still).append(tr)
        book["open"] = still
        if closed:
            with open(self._CAND_CLOSED, "a") as fh:
                for tr in closed:
                    fh.write(json.dumps(tr) + "\n")
                    hold = cb.hold_row(tr)
                    if hold:
                        fh.write(json.dumps(hold) + "\n")
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(book))
        tmp.replace(path)
        return {"new": opened, "open": len(still), "closed": len(closed)}

    _VOL_OPEN = "data/vol_book.json"
    _VOL_CLOSED = "data/vol_trades.jsonl"

    async def _vol_chain(self) -> tuple[list, dict]:
        """Delta India's option tickers and the BTC / ETH perpetual prices (public endpoints)."""
        import httpx

        from execution.delta_india import INDIA_URL, USER_AGENT
        base = (getattr(settings, "delta_india_base_url", None) or INDIA_URL).rstrip("/")
        hdr = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        async with httpx.AsyncClient(timeout=15) as c:
            opts = (await c.get(f"{base}/v2/tickers", params={"contract_types": "call_options,put_options"},
                                headers=hdr)).json().get("result") or []
            perps = (await c.get(f"{base}/v2/tickers", params={"contract_types": "perpetual_futures"},
                                 headers=hdr)).json().get("result") or []
        return opts, {str(r["symbol"])[:-3]: float(r["mark_price"]) for r in perps
                      if str(r.get("symbol", "")).endswith("USD") and r.get("mark_price")}

    async def _vol_paper_job(self, now: datetime | None = None) -> dict:
        """Delta-hedged straddles, paper research (analysis/vol_book.py): for BTC and ETH, a daily and a weekly
        at-the-money straddle, one book selling it and one buying it, each kept delta-neutral with the perpetual.
        Every 5 minutes: mark, re-hedge, close 20 minutes before expiry, open the next. No orders."""
        if not settings.vol_paper_enabled:
            return {}
        from analysis import vol_book as vb
        now = (now or datetime.now(UTC)).replace(tzinfo=None)
        path = Path(self._VOL_OPEN)
        try:
            book = json.loads(path.read_text())
        except (OSError, ValueError):
            book = {"open": {}, "started": now.isoformat()}
        try:
            rows, perps = await self._vol_chain()
        except Exception as e:  # noqa: BLE001 - try again next time
            log.warning("vol_chain_failed", error=str(e)[:160])
            return {}
        chain = vb.parse_chain(rows)
        closed, opened = [], 0
        band = settings.vol_hedge_band
        for u in [x.strip().upper() for x in settings.vol_paper_underlyings.split(",") if x.strip()]:
            price = perps.get(u)
            if not price:
                continue
            for tenor in vb.TENORS:
                for side_name, side in (("sell", -1), ("buy", 1)):
                    key = f"{u}|{tenor}|{side_name}"
                    pos = book["open"].get(key)
                    if pos is not None:
                        legs = chain.get(u, {}).get(pos["expiry"], {}).get(float(pos["strike"]))
                        exp = datetime.fromisoformat(pos["expiry"])
                        if now >= exp or (now >= exp - vb.CLOSE_BEFORE and vb.tradable(legs)):
                            closed.append(vb.close(pos, legs if now < exp else None, price, now))
                            del book["open"][key]
                        else:
                            vb.step(pos, legs, price, now, band)
                    if key not in book["open"]:
                        pk = vb.pick(chain.get(u, {}), price, now, tenor)
                        if pk:
                            legs = chain[u][pk[0]][pk[1]]
                            book["open"][key] = vb.open_pos(key, u, tenor, side, pk[0], pk[1], legs, price, now,
                                                            settings.vol_notional_usd, band)
                            opened += 1
        if closed:
            with open(self._VOL_CLOSED, "a") as fh:
                for pos in closed:
                    fh.write(json.dumps(pos) + "\n")
        book["checked"] = now.isoformat()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(book))
        tmp.replace(path)
        return {"open": len(book["open"]), "opened": opened, "closed": len(closed)}

    def _bracket_side_labels(self, side: int, st, ctx: dict, funding: float | None = None) -> dict:
        """News, sentiment, funding and event labels for one trade side (owner, 21 Oct 2026: "in this news will help
        us more as per my thinking"). Labels only - nothing here decides a trade."""
        def way(x, thr):
            return "none" if x is None else "with" if x * side > thr else "against" if x * side < -thr else "neutral"
        coin_news = getattr(st, "sentiment_score", None) if getattr(st, "sentiment_news_count", 0) else None
        fr = funding
        out = {"coin_news": way(coin_news, 0.1),
               "market_news_6h": way(ctx.get("market_news"), 0.05),
               "ai_briefing": way(ctx.get("briefing_tone"), 0.1),
               "btc_24h": way(ctx.get("btc_24h"), 1.0),
               "funding": "none" if fr is None else "our side pays" if fr * side > 0.00005
               else "other side pays" if fr * side < -0.00005 else "flat",
               "fear_greed": ctx.get("fear_greed", "unknown"), "event_window": ctx.get("event_window", "none")}
        return out

    async def _bracket_level_scan(self, book: dict, now: datetime, states: dict) -> int:
        """Support / resistance setups on every watchlist coin (analysis/level_signals.py), each opened as a bracket
        trade with its mirror and labelled with price context, news and sentiment. One per coin per 6 hours."""
        import httpx

        from analysis import bracket_book as bb
        from analysis import level_signals as ls
        from analysis import swing_book as sb
        from analysis.lab import features as F
        from collectors import v2_feed
        async with AsyncSessionFactory() as session:
            repo = Repository(session)
            news = await repo.news_sentiment_since(hours=6)
            brief = await repo.latest_briefing()
        mkt = [n for n in news if str(n.symbol).lower() in ("all", "btc", "btcusdt", "crypto")]
        w = sum(n.confidence or 0.5 for n in mkt)
        fg = getattr(self, "fear_greed", None)
        fgv = getattr(fg, "value", None)
        btc = states.get("btcusdt")
        b_ts = getattr(brief, "created_at", None) if brief is not None else None
        ctx = {"market_news": (sum(n.score * (n.confidence or 0.5) for n in mkt) / w) if w else None,
               "briefing_tone": brief.risk_tone if brief is not None and b_ts is not None
               and now - (b_ts.replace(tzinfo=None) if b_ts.tzinfo else b_ts) < timedelta(hours=4) else None,
               "btc_24h": getattr(btc, "price_change_24h_pct", None) if btc is not None else None,
               "fear_greed": "unknown" if fgv is None else "extreme fear" if fgv < 25 else "fear" if fgv < 45
               else "neutral" if fgv <= 55 else "greed" if fgv <= 75 else "extreme greed",
               "event_window": "event window" if self._blackout(now) is not None else "none"}
        last = book.setdefault("level_last", {})
        now_ms = int(now.replace(tzinfo=UTC).timestamp() * 1000)
        added = 0
        async with httpx.AsyncClient() as client:
            for sym in sorted(states):
                try:
                    b = await sb.fetch_bars(client, sym.upper(), now_ms, "1h", limit=400)
                except Exception:  # noqa: BLE001 - one coin failing must not stop the rest
                    continue
                if b is None or len(b.c) < 210:
                    continue
                i = len(b.c) - 1
                if last.get(sym) and int(b.t[i]) - int(last[sym]) < 6 * 3_600_000:
                    continue
                ph, pl = ls.pivots(b.h, b.l)
                setup = ls.setup_at(i, b.o, b.h, b.l, b.c, ph, pl)
                if setup is None:
                    continue
                last[sym] = int(b.t[i])
                ema200, atr = F.ema(b.c, 200), F.atr(b.h, b.l, b.c)
                # coin state only carries funding when the CoinDCX feed runs; otherwise the last Binance print
                fr = getattr(states.get(sym), "funding_rate_per_8h", None)
                if fr is None:
                    f = await v2_feed.fetch_funding(sym.upper(), limit=1)
                    fr = float(f.last_funding_rate.iloc[-1]) if f is not None and len(f) else None
                for role, side in (("primary", setup["side"]), ("mirror", -setup["side"])):
                    labels = {"setup": setup["setup"], "level": "swept" if setup["swept"] else "touched",
                              "touches": str(min(setup["touches"], 5)) + ("+" if setup["touches"] >= 5 else ""),
                              **ls.price_labels(i, b.c, side, ema200, atr),
                              **self._bracket_side_labels(side, states.get(sym), ctx, fr),
                              "btc": bb.btc_label(side, ctx.get("btc_24h"))}
                    for v in bb.VARIANTS:
                        book["open"].append(bb.open_trade(f"lv:{sym}:{int(b.t[i])}:{role}", sym, side,
                                                          "levels_" + setup["setup"].replace(" ", "_"), role, "levels",
                                                          now, float(b.c[i]), labels=labels, variant=v))
                    added += 1
        log.info("bracket_level_scan", added=added, coins=len(states))
        return added

    _PARITY_FILE = "data/parity_report.json"

    async def _parity_job(self, days: float = 2.0, alert: bool = True) -> dict:
        """Backtest = live check (analysis/parity.py, owner 19 Oct 2026). Swing signals: every closed 4h / 8h bar of
        the last `days`, the live log against the live computation re-run on the same Delta bars (a mismatch is a
        scanner fault), against a longer warm-up on the same bars, and against Binance with long history (the
        backtest's view). Execution: every live Delta position against its paper copy. Writes data/parity_report.json;
        Telegram only when something does not match."""
        import httpx

        from analysis import parity as par
        from analysis import swing_book as sb
        from analysis.instruments import delta_contract_for
        from analysis.lab.runner import CRYPTO
        from execution.delta_book import STATE_PATH
        now = datetime.now(UTC)
        now_ms = int(now.timestamp() * 1000)
        specs = sb.parse_specs(settings.swing_strategies)
        async with AsyncSessionFactory() as session:
            repo = Repository(session)
            logged = await repo.swing_signals_since(int(days) + 2)
            running = await repo.running_cycles()
            paper_rows = await repo.get_open_positions(running[-1].id) if running else []
        extra = [x.strip().upper() for x in (settings.swing_extra_symbols or "").split(",") if x.strip()]
        symbols = list(dict.fromkeys(CRYPTO + extra))
        sp = par.SignalParity()
        fetch_errors: list[str] = []
        need = par.LIVE_WINDOW + int(days * 86_400_000 // min(par.INTERVAL_MS["4h"], par.INTERVAL_MS["8h"])) + 400
        async with httpx.AsyncClient() as client:
            for tf in sb.timeframes(specs):
                live = par.logged_live_fires(logged, tf)
                for sym in symbols:
                    try:
                        bars = await sb.fetch_bars(client, sym, now_ms, tf, limit=need)     # the live data path
                        r = await client.get(sb.FAPI_KLINES, params={"symbol": sym, "interval": tf, "limit": 1500},
                                             timeout=15)
                        r.raise_for_status()
                        back_bars = sb.bars_from_klines(sym, r.json(), now_ms, tf)
                    except Exception as e:  # noqa: BLE001 - one coin failing must not stop the rest
                        fetch_errors.append(f"{sym}@{tf}: {str(e)[:60]}")
                        continue
                    if bars is None or back_bars is None:
                        fetch_errors.append(f"{sym}@{tf}: no bars")
                        continue
                    opens = par.recent_bar_opens(bars, days, now_ms)
                    par.compare_signals(sym, tf, opens, {t: v for (s_, t), v in live.items() if s_ == sym},
                                        par.fires_windowed(bars, specs, opens, par.LIVE_WINDOW),
                                        par.fires_full(bars, specs, opens), par.fires_full(back_bars, specs, opens),
                                        None, sp)
        try:
            live_state = json.loads(STATE_PATH.read_text())
        except (OSError, ValueError):
            live_state = {}
        live_positions = live_state.get("positions") or {}
        live_wallet = float((live_state.get("day") or {}).get("start_inr") or 0.0)
        paper_equity = (float(running[-1].wallet) + sum(float(p.margin) for p in paper_rows)) if running else 0.0
        try:
            marks = await self._perp_prices()
        except Exception:  # noqa: BLE001
            marks = {}
        ex = par.execution_parity(live_positions, paper_rows, marks, delta_contract_for, live_wallet_inr=live_wallet,
                                  paper_equity_inr=paper_equity, rate=self._delta_usd_inr(),
                                  max_risk_pct=max(settings.delta_india_risk_pct, settings.delta_india_round_up_risk_pct) * 100)
        report = {"ran_at": now.isoformat(), "days": days, "summary": par.summary(sp, ex),
                  "signal_faults": sp.faults, "expected_skips": sp.expected_skips[:30],
                  "warmup_diffs": sp.warmup_diffs[:30], "venue_diffs": sp.venue_diffs[:30],
                  "execution": ex, "fetch_errors": fetch_errors}
        self._parity_last = report
        try:
            Path(self._PARITY_FILE).write_text(json.dumps(report, default=str))
        except OSError:
            pass
        sm = report["summary"]
        log.info("parity_check", **{k: v for k, v in sm.items()})
        if alert and not sm["ok"]:
            lines = [f"⚠️ Backtest = live check: {sm['signal_faults']} signal mismatch(es), "
                     f"{sm['execution_problems']} execution problem(s) (last {days:g} days)"]
            lines += [f"- {f['symbol']} {f['tf']} bar {f['bar_close']}: live {f['live']}, replay {f['replay']}"
                      for f in sp.faults[:5]]
            lines += [f"- {r['symbol']}: {p}" for r in ex for p in r["problems"]][:5]
            try:
                await self.notifier.send_text("\n".join(lines))
            except Exception:  # noqa: BLE001
                pass
        return report

    async def _live_book_guard(self, symbol: str, side: int, contracts: int, stop_frac: float,
                               live_coins: set[str]) -> str:
        """The live book's spread / depth refusal (execution/entry_guard.py), run for paper when it copies a coin live
        would trade with real money on - so paper skips what live skips. '' when the order may go."""
        if not (settings.delta_india_mode == "live" and settings.delta_india_live_orders
                and not settings.delta_india_kill_switch and symbol.lower() in live_coins):
            return ""
        from execution.entry_guard import check as book_check
        book = await self.delta_market.fetch_orderbook(symbol)
        if book is None:
            return "orderbook_unreadable"
        g = book_check(book, "buy" if side > 0 else "sell", contracts, stop_frac,
                       float(settings.delta_india_max_spread_pct), float(settings.delta_india_max_slippage_r))
        return g.reason

    @staticmethod
    def _spec_of_pos(pos) -> str:
        """The strategy identity of a paper swing position, which names its own record on Delta (several per coin)."""
        from analysis import swing_book as sb
        return sb.spec_of(getattr(pos, "signal_type", ""), getattr(pos, "timeframe", ""))

    async def _mirror_delta_india(self, symbol: str, side_word: str, entry: float, stop: float,
                                  target: float, signal_type: str, usdt_inr: float = 83.0, timeframe: str = "") -> bool:
        """Copy a paper swing open to every active Delta book (live first, then the demo). True when the live book
        took it."""
        from analysis import swing_book as sb
        live_ok = False
        for book in self._delta_targets():
            plan = await self._delta_call_one(book, "on_paper_open", symbol, side_word, entry, stop, target,
                                              signal_type, sb.spec_of(signal_type, timeframe), sb.per_coin_limit(),
                                              usdt_inr=usdt_inr)
            if plan is None:
                continue
            log.info("delta_india_mirror", symbol=symbol, target=book, ok=plan.ok, reason=plan.reason,
                     delta=plan.delta_symbol, size=plan.size, risk_inr=round(plan.risk_inr, 2),
                     leverage=getattr(plan, "leverage", 0), live_orders=bool(settings.delta_india_live_orders))
            if book == "live":
                live_ok = bool(plan.ok)
                try:                                     # an alert failure must never touch the order
                    text = live_order_alert(plan, settings.delta_india_risk_pct)
                    if text:
                        await self.notifier.send_text(text, parse_mode=ParseMode.HTML)
                except Exception as e:  # noqa: BLE001
                    log.warning("live_order_alert_failed", error=str(e)[:120])
                if live_ok and settings.delta_india_live_orders:      # real orders placed: tell the channel
                    await self._channel_post("open", symbol, side_word, signal_type, timeframe)
        return live_ok

    async def _channel_post(self, kind: str, symbol: str, *args) -> None:
        """Friends' channel of live trades (notifications/channel_feed.py): coin, direction, setup and how it ended,
        never a price or amount. kind 'open' (side_word, signal_type, timeframe) or 'close' (reason, in_profit).
        A close is posted only for a trade whose open was posted. Never raises: a post must not touch trading."""
        if not (settings.telegram_channel_id or "").strip():
            return
        try:
            from notifications.channel_feed import ChannelFeed
            feed = ChannelFeed()
            text = feed.opened(symbol, *args) if kind == "open" else feed.closed(symbol, *args)
            if text:
                await self.notifier.send_channel(text, parse_mode=ParseMode.HTML)
        except Exception as e:  # noqa: BLE001
            log.warning("channel_post_failed", kind=kind, symbol=symbol, error=str(e)[:120])

    async def _log_signal(self, sig, suppressed_by: str = "", **extra) -> int:
        """
        Record a signal, whether or not it was published.

        A suppressed row carries the name of the filter that stopped it and
        is otherwise identical, so the outcome resolver scores it the same
        way. That is what makes "what did this filter cost me" answerable
        instead of a matter of opinion.

        `**extra` passes through mirror-review lineage columns
        (mirror_of_log_id, review_round, parent_signal_id) — empty/zero for
        every call site that predates that feature, so this is a no-op
        unless a caller opts in.
        """
        trade_mode = extra.pop("trade_mode", getattr(sig, "trade_mode", "intraday"))
        veto_reason = extra.pop("veto_reason", getattr(sig, "veto_reason", ""))
        try:
            async with AsyncSessionFactory() as session:
                repo_ = Repository(session)
                log_id = await repo_.log_crypto_signal(
                    symbol=sig.symbol,
                    signal_type=sig.signal_type,
                    direction=sig.direction,
                    trigger_description=sig.trigger_description,
                    confidence=sig.confidence,
                    current_price=sig.current_price,
                    target_price=sig.target_price,
                    stop_loss=sig.stop_loss,
                    edge_pct=sig.edge_pct,
                    stake_pct=sig.stake_pct,
                    timeframe=sig.timeframe,
                    sentiment_score=sig.sentiment_score,
                    indicators_summary=sig.indicators_summary,
                    suppressed_by=suppressed_by,
                    candidate_role=getattr(sig, "candidate_role", "primary"),
                    trade_mode=trade_mode,
                    veto_reason=veto_reason,
                    **extra,
                )
                # The pre-trade review ran before this row existed; link it now so it can be scored.
                if log_id:
                    await repo_.link_pre_reviews(sig.symbol, sig.signal_type, log_id)
                return log_id
        except Exception:
            log.exception("crypto_signal_db_log_failed", symbol=sig.symbol)
            return 0

    async def _mark_skipped(self, log_id: int, reason: str) -> None:
        """Never let a failure here interrupt the tick that called it — an
        unexplained Signals card is a worse night than a missing one."""
        try:
            async with AsyncSessionFactory() as session:
                await Repository(session).mark_signal_skipped(log_id, reason)
        except Exception:
            log.debug("signal_skip_reason_not_saved", log_id=log_id, reason=reason)

    async def _mark_rejected(self, log_id: int, reason: str) -> None:
        """A mirror-review candidate stopped tracking without a trade."""
        try:
            async with AsyncSessionFactory() as session:
                await Repository(session).mark_signal_rejected(log_id, reason)
        except Exception:
            log.debug("signal_rejection_reason_not_saved", log_id=log_id, reason=reason)

    async def _mark_traded(self, log_id: int) -> None:
        """A mirror-review candidate won and was queued as a paper trade."""
        try:
            async with AsyncSessionFactory() as session:
                await Repository(session).mark_signal_traded_with_review(log_id)
        except Exception:
            log.debug("signal_traded_mark_not_saved", log_id=log_id)

    async def _ai_review_candidate(self, sig, state, states, scfg) -> tuple[str, str]:
        """
        Run one Groq AI review round on `sig` in place (mutates sig.confidence
        and sig.ai_review) and returns (verdict, ai_summary).

        The same call the original single-candidate path made, pulled out so
        mirror review can run it independently for a primary, a mirror, and
        any later re-review round, without duplicating the Groq/save_review
        plumbing three times over.
        """
        if not (self.groq_sentinel.is_available and settings.groq_signal_review_enabled):
            return "", ""
        if not _family_may_trade(sig):
            return "", ""          # shadow-only signals never trade: an AI review would only spend the free-tier quota
        news, briefing_id = await self._news_context(sig.symbol)
        delta, ai_summary, verdict = await self.groq_sentinel.review_signal_candidate(
            sig, state, model=scfg.groq_model, book=states, news=news)
        if verdict == "REJECT":
            delta = -abs(settings.groq_reject_penalty)
        elif verdict == "CAUTION":
            # Guaranteed minimum cost: takes whichever is more negative, the
            # model's own delta or this floor, so a CAUTION that came back
            # with delta 0.0 still costs something.
            delta = min(delta, -settings.groq_caution_min_penalty)
        if ai_summary:
            sig.ai_review = ai_summary
        try:
            async with AsyncSessionFactory() as s2:
                await Repository(s2).save_review(
                    "pre", sig.symbol, signal_type=sig.signal_type,
                    verdict=verdict, summary=ai_summary,
                    factors=self.groq_sentinel.last_factors,
                    confidence_delta=delta,
                    model=self.groq_sentinel.last_model or "no_answer",
                    latency_ms=self.groq_sentinel.last_latency_ms,
                    briefing_id=briefing_id, news_context=news,
                    **self._review_extras(state))
        except Exception:
            log.debug("mirror_review_not_saved", symbol=sig.symbol,
                      role=getattr(sig, "candidate_role", "primary"))
        before = sig.confidence
        if verdict == "REJECT":
            sig.confidence = 0.0
            sig.veto_reason = f"AI Hard Veto: {ai_summary}"
        else:
            sig.confidence = max(0.50, min(0.95, round(before + delta, 4)))
        return verdict, ai_summary

    async def _ai_review_pair(
        self, sig, mirror, state, states, scfg,
    ) -> tuple[tuple[str, str], tuple[str, str]]:
        """
        Round-0 counterpart to _ai_review_candidate: one combined Groq call
        (GroqSentinel.review_signal_pair) judges the primary and the mirror
        together instead of two separate calls back to back — same
        information the two separate calls used to produce, half the AI
        calls. Runs the same per-candidate penalty / save_review /
        confidence-update logic _ai_review_candidate runs, just fed from
        one shared reply instead of making its own call per candidate.

        Only round 0 uses this: the live re-review loop (_mirror_review_job)
        does not always have both sides still tracking to pair up, so it
        keeps calling _ai_review_candidate one at a time.
        """
        if not (self.groq_sentinel.is_available and settings.groq_signal_review_enabled):
            return ("", ""), ("", "")
        if not _family_may_trade(sig):
            return ("", ""), ("", "")
        news, briefing_id = await self._news_context(sig.symbol)
        (delta_p, summary_p, verdict_p), (delta_m, summary_m, verdict_m) = (
            await self.groq_sentinel.review_signal_pair(
                sig, mirror, state, model=scfg.groq_model, book=states, news=news))
        factors_p, factors_m = self.groq_sentinel.last_factors_pair

        for cand_sig, verdict, delta, summary, factors in (
            (sig, verdict_p, delta_p, summary_p, factors_p),
            (mirror, verdict_m, delta_m, summary_m, factors_m),
        ):
            if verdict == "REJECT":
                delta = -abs(settings.groq_reject_penalty)
            elif verdict == "CAUTION":
                delta = min(delta, -settings.groq_caution_min_penalty)
            if summary:
                cand_sig.ai_review = summary
            try:
                async with AsyncSessionFactory() as s2:
                    await Repository(s2).save_review(
                        "pre", cand_sig.symbol, signal_type=cand_sig.signal_type,
                        verdict=verdict, summary=summary, factors=factors,
                        confidence_delta=delta,
                        model=self.groq_sentinel.last_model or "no_answer",
                        latency_ms=self.groq_sentinel.last_latency_ms,
                        briefing_id=briefing_id, news_context=news,
                        **self._review_extras(state))
            except Exception:
                log.debug("mirror_review_not_saved", symbol=cand_sig.symbol,
                          role=getattr(cand_sig, "candidate_role", "primary"))
            before = cand_sig.confidence
            cand_sig.confidence = max(0.50, min(0.95, round(before + delta, 4)))

        return (verdict_p, summary_p), (verdict_m, summary_m)

    async def _settle_mirror_round(self, pair: TrackedPair, round_winners: list[TrackedCandidate],
                                    pcfg, states: dict) -> None:
        """
        One or two candidates just cleared pcfg.min_confidence on the same
        tick. Higher confidence wins outright; the loser (and anything else
        still tracking in the pair) is marked rejected — only one direction
        per symbol ever opens.
        """
        winner = max(round_winners, key=lambda c: c.signal.confidence)
        winner.state = "traded"
        state = states.get(winner.signal.symbol)
        if not settings.mirror_review_can_trade:
            # Won its round, but the trading switch is off: log it exactly
            # like a normal "why no trade" skip, so the review trail reads
            # "Not traded — mirror trading switch is off" instead of
            # "Traded" — the whole point of the second switch is that this
            # branch is indistinguishable from a real trade in every way
            # except that nothing opens.
            await self._mark_skipped(winner.log_id, "mirror_trading_disabled")
        elif pcfg.enabled:
            self._pending_paper_signals.append((winner.signal, state))
            await self._mark_traded(winner.log_id)
        else:
            await self._mark_skipped(winner.log_id, "paper_trading_off")
        log.info("mirror_candidate_won", symbol=winner.signal.symbol,
                 role=winner.signal.candidate_role, direction=winner.signal.direction,
                 confidence=winner.signal.confidence, round=winner.review_round,
                 would_trade_only=not settings.mirror_review_can_trade)

        for cand in pair.candidates():
            if cand is winner or cand.state != "tracking":
                continue
            cand.state = "rejected"
            cand.rejection_reason = "opposite_side_won"
            await self._mark_rejected(cand.log_id, "opposite_side_won")

    async def _handle_mirror_candidates(self, sig, state, states, scfg, pcfg) -> None:
        """
        Round-0 of the mirror-review feature (settings.mirror_review_enabled):
        build the opposite-direction candidate, review both together in one
        combined Groq call (_ai_review_pair — independent verdicts on each,
        half the calls two separate reviews used to cost), and either open
        the stronger one immediately (today's behaviour, preserved for
        signals already confident enough) or hold both for the live
        re-review loop (_mirror_review_job).
        """
        mirror = make_mirror_signal(sig)
        now = datetime.now(UTC)

        (verdict_p, summary_p), (verdict_m, summary_m) = (
            await self._ai_review_pair(sig, mirror, state, states, scfg))

        primary_log_id = await self._log_signal(sig)
        sig.log_id = primary_log_id
        mirror_log_id = await self._log_signal(mirror, mirror_of_log_id=primary_log_id)
        mirror.log_id = mirror_log_id

        if verdict_p != "REJECT":
            msg = format_crypto_signal(sig)
            if _signal_alert_due(sig):
                await self.notifier.send_text(msg, parse_mode=ParseMode.HTML)

        pair = TrackedPair()
        for cand_sig, verdict, summary, log_id in (
            (sig, verdict_p, summary_p, primary_log_id),
            (mirror, verdict_m, summary_m, mirror_log_id),
        ):
            if verdict == "REJECT":
                await self._mark_rejected(log_id, summary or "ai_review")
                continue
            cand = TrackedCandidate(signal=cand_sig, log_id=log_id, root_log_id=log_id,
                                     last_ai_review_at=now,
                                     last_reviewed_confidence=cand_sig.confidence)
            if cand_sig is sig:
                pair.primary = cand
            else:
                pair.mirror = cand

        states_by_symbol = {st.symbol: st for st in states}
        round_winners = [c for c in pair.candidates()
                        if c.signal.confidence >= pcfg.min_confidence]
        if round_winners:
            await self._settle_mirror_round(pair, round_winners, pcfg, states_by_symbol)

        for cand in pair.candidates():
            if cand.state == "tracking":
                # Sentinel, not a real "why no trade" reason: distinguishes
                # a row still being tracked from one that opened (empty)
                # on the Signals page's review trail. Cleared the moment
                # this candidate wins or is rejected.
                await self._mark_skipped(cand.log_id, "mirror_review_tracking")

        if any(c.state == "tracking" for c in pair.candidates()):
            self._tracked_signal_pairs[primary_log_id] = pair

        log.info("mirror_candidates_processed", symbol=sig.symbol, type=sig.signal_type,
                 primary_confidence=sig.confidence, mirror_confidence=mirror.confidence,
                 primary_verdict=verdict_p, mirror_verdict=verdict_m)

    async def _mirror_review_job(self) -> None:
        """
        Live re-review loop (every crypto_analysis tick): for every
        candidate still "tracking", cheaply recompute a local confidence
        estimate and only spend an AI call on it once enough of its own
        timeframe has elapsed AND that local estimate has moved enough to
        be worth a second opinion — capped at mirror_review_max_rounds
        re-reviews per candidate (3 AI calls total, including round 0).
        """
        if not settings.mirror_review_enabled or not self._tracked_signal_pairs:
            return
        try:
            async with AsyncSessionFactory() as session:
                repo = Repository(session)
                scfg = await repo.get_strategy_config()
                pcfg = await repo.get_paper_config()

            all_states = await self.crypto_store.get_all()
            states_by_symbol = {st.symbol: st for st in all_states}
            now = datetime.now(UTC)

            finished_keys = []
            for pair_key, pair in list(self._tracked_signal_pairs.items()):
                round_winners: list[TrackedCandidate] = []

                for cand in pair.candidates():
                    if cand.state != "tracking":
                        continue
                    st = states_by_symbol.get(cand.signal.symbol)
                    if st is None or st.current_price <= 0:
                        continue

                    ep = elapsed_pct(cand.signal, now)

                    breach = breach_reason(cand.signal, st.current_price)
                    if breach:
                        cand.state = "rejected"
                        cand.rejection_reason = breach
                        await self._mark_rejected(cand.log_id, breach)
                        continue

                    if ep >= 1.0:
                        cand.state = "rejected"
                        cand.rejection_reason = "ai_review_timed_out"
                        await self._mark_rejected(cand.log_id, "ai_review_timed_out")
                        continue

                    local_conf = local_confidence_estimate(cand.signal, st)
                    if not should_call_again(
                            elapsed_ratio=ep,
                            min_elapsed_ratio=settings.mirror_review_min_elapsed_pct,
                            current_value=local_conf,
                            last_value=cand.last_reviewed_confidence,
                            min_delta=settings.mirror_review_confidence_delta_threshold):
                        continue
                    if cand.review_round >= settings.mirror_review_max_rounds:
                        # Budget exhausted — keep tracking silently until it
                        # either times out (ep >= 1.0, above) or the other
                        # side confirms first.
                        continue

                    cand.signal.current_price = st.current_price
                    cand.signal.confidence = local_conf
                    verdict, summary = await self._ai_review_candidate(
                        cand.signal, st, list(states_by_symbol.values()), scfg)
                    cand.review_round += 1
                    cand.last_ai_review_at = now
                    cand.last_reviewed_confidence = cand.signal.confidence

                    new_log_id = await self._log_signal(
                        cand.signal,
                        review_round=cand.review_round,
                        parent_signal_id=cand.root_log_id,
                        mirror_of_log_id=(pair_key if cand is pair.mirror else 0),
                    )
                    cand.log_id = new_log_id or cand.log_id

                    if verdict == "REJECT":
                        cand.state = "rejected"
                        cand.rejection_reason = summary or "ai_review"
                        await self._mark_rejected(cand.log_id, summary or "ai_review")
                        continue

                    if cand.signal.confidence >= pcfg.min_confidence:
                        round_winners.append(cand)
                    else:
                        await self._mark_skipped(cand.log_id, "mirror_review_tracking")

                if round_winners:
                    await self._settle_mirror_round(pair, round_winners, pcfg, states_by_symbol)

                if pair.all_settled():
                    finished_keys.append(pair_key)

            for key in finished_keys:
                self._tracked_signal_pairs.pop(key, None)
        except Exception:
            log.exception("mirror_review_job_failed")

    async def _review_open_position(self, pos, state, cfg, now, wallet, repo):
        """
        Hold, close early, or tighten the trail — decided every tick.

        Losing positions are the ones that get reviewed against the 75%
        threshold, because they are the ones costing money. Winners are left to
        the trail, whose distance is set by the same local confidence: more
        confidence buys a looser trail, less takes what is on the table.

        Rate-limited per position, not per tick. The tick runs every thirty
        seconds and no market changes its mind that often; without this, one
        position open for two hours would be 240 reviews.
        """
        from analysis.position_review import review_position, trail_r_for_confidence

        if not settings.position_review_enabled:
            return None

        # Gross, not net: fees are already sunk at entry and would make every
        # freshly opened position look like a loser for its first few minutes,
        # which is exactly when there is least to judge.
        losing = pos.gross_pnl(state.current_price) < 0

        # Both sides are reviewed, and both scores include the model's read.
        # They are reviewed at different rates because they are asking for
        # different things: a losing position is deciding whether to exist,
        # which is worth checking often, while a winning one is only choosing
        # how much rope to give its trail — and the trail already bounds what
        # that decision can cost.
        gap = (settings.position_review_interval_seconds if losing
               else settings.position_review_interval_seconds_winning)
        last = self._last_position_review.get(pos.symbol)
        if last is not None and (now - last).total_seconds() < gap:
            return None
        self._last_position_review[pos.symbol] = now

        news, briefing_id = await self._news_context(pos.symbol)
        review = await review_position(pos, state, now, losing=losing, news=news)
        if review.asked_model:
            # Every model-backed hold/close decision is kept with the news it
            # saw, so the local model can later relate it to what happened.
            # Its own session: the tick's session must only commit what the
            # tick itself decided.
            margin = getattr(pos, "margin", 0) or 0
            async with AsyncSessionFactory() as s2:
                await Repository(s2).save_review(
                    "hold", pos.symbol, signal_type=pos.signal_type or "",
                    verdict=review.verdict, factors=review.factors, summary=review.summary,
                    confidence_delta=round(review.confidence - review.trend, 4),
                    pnl_pct=(round(pos.gross_pnl(state.current_price) / margin * 100, 4)
                             if margin else 0.0),
                    model=review.model, latency_ms=review.latency_ms,
                    briefing_id=briefing_id, news_context=news,
                    **self._review_extras(state))

        if not losing:
            # A winner is never closed on a score — the trail does that, and
            # the score only decides how far behind price it rides.
            if cfg.trailing is not None and cfg.trailing.enabled:
                pos.trail_r_override = trail_r_for_confidence(review.confidence)
                # Apply it on this tick. The trail already ran inside
                # resolve_at_price with the old distance; without this the
                # new one would wait a tick, and before it was persisted it
                # never applied at all.
                from analysis.paper_cycle import fees_for
                pos.update_trail(state.current_price, state.current_price,
                                 cfg.trailing, fees_for(pos.symbol))
            if review.confidence >= 0.70 and pos.extend_runner(state.current_price, r_extension=2.0):
                self._tick_notes.append(
                    f"AI Runner Extension: target extended to {pos.target_price:.6g}, "
                    f"stop {pos.stop_price:.6g} (confidence {review.confidence:.2f})"
                )
            return None

        if review.hold:
            self._close_votes.pop(pos.symbol, None)
            return None

        if review.asked_model:
            self._tick_notes.append(
                f"AI review: {review.verdict} · confidence {review.confidence:.2f} "
                f"(chart read {review.trend:.2f}) · {review.summary[:140]}")

        # Unconditional minimum hold guard: NO position may be closed early for conviction loss
        # before the minimum hold time has elapsed (default 30 min, minimum 15 min).
        held = (now - pos.opened_at).total_seconds() / 60.0
        if held < max(15.0, float(settings.position_review_min_hold_minutes)):
            log.info("position_close_too_early", symbol=pos.symbol,
                     held_minutes=round(held, 1),
                     min_required=max(15.0, float(settings.position_review_min_hold_minutes)))
            return None
        if review.asked_model and settings.position_review_confirm_close:
            first = self._close_votes.get(pos.symbol)
            gap = settings.position_review_confirm_gap_minutes * 60
            window = max(settings.position_review_interval_seconds * 3, gap * 3)
            age = (now - first).total_seconds() if first is not None else None
            if age is None or age > window:
                self._close_votes[pos.symbol] = now
                self._tick_notes.append("AI close vote 1 of 2: waiting for confirmation")
                log.info("position_close_pending_confirmation", symbol=pos.symbol,
                         confidence=round(review.confidence, 3))
                return None
            if age < gap:
                return None
        self._close_votes.pop(pos.symbol, None)

        from analysis.paper_trading import ExitReason, close_position
        from analysis.paper_cycle import fees_for

        log.info("position_closed_early", symbol=pos.symbol,
                 confidence=round(review.confidence, 3), factors=review.factors,
                 summary=review.summary)
        return close_position(pos, state.current_price, ExitReason.CONVICTION_LOST,
                              now, fees_for(pos.symbol), wallet)

    async def _post_trade_note(self, pos, cycle_id: int, facts: dict, telegram: bool) -> str:
        """Write one trade note (AI plan step 7) onto the trade card and to Telegram. Never raises; no note on failure."""
        from analysis.trade_notes import write_note
        try:
            note, served_by = await write_note(facts)
            if not note:
                log.info("trade_note_unavailable", symbol=pos.symbol, kind=facts.get("kind"))
                return ""
            async with AsyncSessionFactory() as session:
                await Repository(session).add_trade_events([_event(
                    pos, cycle_id, datetime.now(UTC), "note", field=facts.get("kind", ""), note=f"{note} ({served_by})")])
            if telegram:
                head = "🗒 <b>Trade note</b>" + (" · closed" if facts.get("kind") == "close" else "")
                await self.notifier.send_text(f"{head} · {pos.symbol.upper()}\n{html.escape(note)}",
                                              parse_mode=ParseMode.HTML)
            return note
        except Exception as e:  # noqa: BLE001
            log.warning("trade_note_failed", symbol=getattr(pos, "symbol", "?"), error=str(e)[:120])
            return ""

    async def _close_trade_note(self, pos, row, trade, cycle_id: int, telegram: bool) -> str:
        """The closing note: how it ended, and the news that came while the trade was open."""
        import math

        from analysis.trade_notes import close_facts
        now = datetime.now(UTC)
        heads = []
        try:
            opened = row.opened_at.replace(tzinfo=None) if row.opened_at.tzinfo else row.opened_at
            hours = math.ceil((now.replace(tzinfo=None) - opened).total_seconds() / 3600) + 1
            async with AsyncSessionFactory() as session:
                rows = await Repository(session).news_sentiment_since(min(hours, 24 * 8), limit=500)
            coin = row.symbol.lower()
            heads = [(r.published_at, (r.source or "").split(":")[0], r.headline) for r in rows
                     if r.published_at >= opened and r.event_type != "noise" and r.symbol in (coin, "all")
                     and not (r.source or "").startswith("web_briefing")]
        except Exception as e:  # noqa: BLE001 - a note without news is still a note
            log.info("trade_note_news_unavailable", symbol=row.symbol, error=str(e)[:100])
        return await self._post_trade_note(pos, cycle_id, close_facts(row, trade, heads, now), telegram)

    async def _review_closed_trade(self, trade, row) -> None:
        """
        Ask what the trade taught, once the answer is in.

        Runs as its own task. Nothing downstream waits on it, and a review
        that fails should cost nothing but the review — the trade is already
        closed and booked by the time this starts.
        """
        try:
            pre = ""
            news, briefing_id = await self._news_context(row.symbol)
            state = await self.crypto_store.get(row.symbol)
            async with AsyncSessionFactory() as session:
                repo = Repository(session)
                review = await self.groq_sentinel.review_closed_trade(
                    ClosedTradeView(trade, row), pre_review=pre, news=news)
                if not review:
                    return
                await repo.save_review(
                    "post", row.symbol,
                    signal_type=row.signal_type,
                    verdict=review.get("verdict", ""),
                    factors=review.get("factors", ""),
                    summary=review.get("summary", ""),
                    outcome=trade.reason.value,
                    pnl_pct=round(trade.return_on_margin * 100, 4),
                    model=review.get("model", ""),
                    latency_ms=review.get("latency_ms", 0),
                    briefing_id=briefing_id, news_context=news,
                    **self._review_extras(state),
                )
        except Exception:
            log.debug("post_review_failed", symbol=getattr(row, "symbol", "?"))

    def _apply_sentiment(self, sig, funding: float | None = None):
        """Let sentiment nudge confidence — it never creates or blocks a signal."""
        if not settings.sentiment_feeds_enabled:
            return sig
        adjusted, reasons = adjust_confidence(
            sig.confidence, sig.direction, self.fear_greed, funding)
        if adjusted == sig.confidence:
            return sig
        return replace(sig, confidence=adjusted,
                       indicators_summary=" | ".join([sig.indicators_summary, *reasons]))


    async def _resolve_signal_outcomes_job(self) -> None:
        """
        Label past intraday signals won / lost / expired (analysis/signal_resolution.py has the rules).

        Each signal is judged on its own claim - target within its timeframe (e.g. '81m') - on the 1m bars that open
        after it, stop first when a bar touches both, expired only once the whole window has been seen. The engine's
        in-memory 1m candles cover the last few hours; when they have a hole at this signal (after a restart, say),
        the bars come from Delta instead, and a signal no source can cover stays pending until it is too old to
        fetch, then is marked no_data rather than given a made-up label. Swing signals are replayed by
        _swing_outcomes_job.
        """
        from analysis.signal_resolution import resolve, window_minutes
        try:
            async with AsyncSessionFactory() as session:
                repo = Repository(session)
                pending = await repo.pending_crypto_signals(older_than_minutes=5, limit=500)
                if not pending:
                    return

                states = {st.symbol: st for st in await self.crypto_store.get_all()}
                now = datetime.now(UTC).replace(tzinfo=None)
                resolved = 0
                for sig in pending:
                    if getattr(sig, "trade_mode", "") == "swing":
                        continue                  # swing signals run for days: _swing_outcomes_job replays them
                    if sig.current_price <= 0.001 or sig.target_price <= 0 or sig.stop_loss <= 0:
                        await repo.resolve_crypto_signal(sig.id, "expired", 0.0)
                        resolved += 1
                        continue
                    window = window_minutes(sig.timeframe)
                    st = states.get(sig.symbol.lower())
                    args = (sig.direction, sig.current_price, sig.target_price, sig.stop_loss, sig.timestamp)
                    res = resolve(*args, (st.candles_1m if st else []) or [], window)
                    if res.status == "gap":
                        res = resolve(*args, await self._signal_bars(sig.symbol, sig.timestamp, now), window)
                    if res.status == "gap":
                        ts = sig.timestamp.replace(tzinfo=None) if sig.timestamp.tzinfo else sig.timestamp
                        if now - ts > timedelta(minutes=window) + timedelta(hours=24):
                            await repo.resolve_crypto_signal(sig.id, "no_data", 0.0)
                            resolved += 1
                        continue
                    if res.status == "running":
                        continue
                    await repo.resolve_crypto_signal(sig.id, res.status, res.pnl_pct)
                    resolved += 1

                if resolved:
                    log.info("signal_outcomes_resolved", resolved=resolved,
                             still_pending=len(pending) - resolved)
        except Exception:
            log.exception("resolve_signal_outcomes_failed")

    async def _signal_bars(self, symbol: str, since: datetime, now: datetime) -> list:
        """Closed 1m bars from a signal's time to now, for the resolver when the in-memory candles have a hole: Delta
        first, Binance's public REST as the fallback; [] when neither answers or the signal is older than one request
        reaches (1,500 bars)."""
        import httpx
        ts = since.astimezone(UTC).replace(tzinfo=None) if since.tzinfo else since
        minutes = int((now - ts).total_seconds() // 60) + 3
        if minutes > 1500:
            return []
        bars: list = []
        dm = getattr(self, "delta_market", None)
        if dm is not None:
            try:
                bars = await dm.fetch_candles(symbol.upper(), "1m", limit=minutes)
            except Exception:  # noqa: BLE001
                bars = []
        if not bars:
            try:
                async with httpx.AsyncClient(timeout=10) as c:
                    r = await c.get("https://fapi.binance.com/fapi/v1/klines", params={
                        "symbol": symbol.upper(), "interval": "1m", "limit": minutes,
                        "startTime": int(ts.replace(tzinfo=UTC).timestamp() * 1000) - 60_000})
                r.raise_for_status()
                bars = [{"timestamp": datetime.fromtimestamp(int(k[0]) / 1000, tz=UTC), "open": float(k[1]),
                         "high": float(k[2]), "low": float(k[3]), "close": float(k[4])} for k in r.json()]
            except Exception:  # noqa: BLE001
                bars = []
        cutoff = now - timedelta(minutes=1)                     # drop the bar still forming
        return [b for b in bars if (b["timestamp"].astimezone(UTC).replace(tzinfo=None)
                                    if b["timestamp"].tzinfo else b["timestamp"]) <= cutoff]

    async def _swing_outcomes_job(self) -> None:
        """Replay every pending swing signal on 1h bars (stop first on a tie, 7-day limit) and record its outcome,
        whether it was traded or skipped. This is what scores the market filter while it is switched on."""
        import httpx

        from analysis import regime_gate
        try:
            async with AsyncSessionFactory() as session:
                rows = [r for r in await Repository(session).swing_signals_since(14) if r.outcome == "pending"]
            if not rows:
                return
            now_ms = int(datetime.now(UTC).timestamp() * 1000)
            hold_ms = settings.swing_hold_minutes * 60_000
            async with httpx.AsyncClient() as client:
                for r in rows:
                    ts = r.timestamp if r.timestamp.tzinfo else r.timestamp.replace(tzinfo=UTC)
                    start = int(ts.timestamp() * 1000)
                    if now_ms - start < 3_600_000 or not (r.current_price > 0 and r.stop_loss > 0 and r.target_price > 0):
                        continue
                    # Delta India 1h bars first (the venue real money trades on); Binance only if Delta has none
                    hours = int((now_ms - start) // 3_600_000) + 2
                    bars = await self.delta_market.fetch_candles(r.symbol, "1h", limit=min(hours, 2000))
                    k = [(int(b["timestamp"].timestamp() * 1000), b["high"], b["low"], b["close"]) for b in bars]
                    k = [x for x in k if x[0] >= start - 3_600_000 and x[0] + 3_600_000 <= now_ms]   # closed bars only
                    if not k:
                        resp = await client.get("https://fapi.binance.com/fapi/v1/klines", timeout=15, params={
                            "symbol": r.symbol.upper(), "interval": "1h", "startTime": start - 3_600_000, "limit": 200})
                        k = [(int(x[0]), float(x[2]), float(x[3]), float(x[4])) for x in resp.json()
                             if int(x[0]) + 3_600_000 <= now_ms]
                    res = regime_gate.virtual_outcome(
                        r.direction, r.current_price, r.stop_loss, r.target_price, [x[0] for x in k],
                        [x[1] for x in k], [x[2] for x in k], [x[3] for x in k], start, hold_ms, now_ms)
                    if res is None:
                        continue
                    outcome, rr = res
                    risk_pct = abs(r.current_price - r.stop_loss) / r.current_price * 100
                    async with AsyncSessionFactory() as session:
                        await Repository(session).resolve_crypto_signal(r.id, outcome, round(rr * risk_pct, 4))
                    log.info("swing_signal_resolved", symbol=r.symbol, strategy=r.signal_type, outcome=outcome, r=round(rr, 2))
        except Exception:
            log.exception("swing_outcomes_failed")

    async def _cleanup_job(self) -> None:
        async with AsyncSessionFactory() as session:
            repo = Repository(session)
            moved = await repo.archive_old_crypto_data()
        log.info("db_cleanup_done", archived=moved)
        # Past a year, rows leave the database for JSON files (owner's rule:
        # at most one year in the DB, nothing deleted).
        if settings.db_retention_days > 0:
            from storage.cold_storage import offload
            try:
                async with AsyncSessionFactory() as session:
                    to_files = await offload(session, Path(settings.cold_storage_dir),
                                             days=settings.db_retention_days)
                log.info("db_cold_storage_done", moved=to_files)
            except Exception:
                log.exception("db_cold_storage_failed")

    async def _research_pass_job(self) -> None:
        """
        Measure the history, then ask the strongest model what to test next.

        The measuring is the valuable half and happens in code, because no
        model computes a rank correlation over tens of thousands of rows —
        asked to, it produces a number shaped like an answer. What the model
        gets is the two-kilobyte result, which is the part it is good at:
        reading a table of weak effects against a cost hurdle and saying
        which one is worth a week.
        """
        from analysis.research_report import (
            ask_for_hypotheses,
            load_and_analyse,
            render,
        )

        try:
            async with AsyncSessionFactory() as session:
                found = await load_and_analyse(
                    session, days=settings.snapshot_retention_days)
            if not found.rows:
                log.info("research_pass_skipped", reason="no labelled snapshots yet")
                return
            self.last_research_text = render(found)
            self.last_research = await ask_for_hypotheses(found)
        except Exception:
            log.exception("research_pass_failed")

    async def _label_snapshots_job(self) -> None:
        """
        Write each snapshot's forward prices, once enough time has passed.

        The columns have existed since the schema was written and nothing has
        ever filled them, so every row in the table has 0.0 for all four. The
        data to fill them was always there — the price half an hour after a
        10:00 snapshot is sitting in the 10:30 snapshot — it was simply never
        joined up. Without this the table is features with no labels, and
        nothing can be fitted on it.

        Only looks at the last few days. At 120 days of retention the table
        holds around 600,000 rows, and loading all of them four times an hour
        to write a few hundred labels would be most of the database's day
        spent on nothing. History restored in bulk needs scripts/backfill_labels.py,
        which is a one-off by design.
        """
        from analysis.snapshot_labeler import backfill_labels

        try:
            async with AsyncSessionFactory() as session:
                await backfill_labels(session)
        except Exception:
            log.exception("snapshot_labelling_failed")

    async def _market_intel_job(self) -> None:
        """Every 15m: refresh free cross-venue intel (Fear & Greed, Binance L/S & Taker, Hyperliquid)."""
        try:
            states = await self.crypto_store.get_all()
            delta_px = {st.symbol.upper(): st.current_price for st in states if st.current_price > 0}
            await self.market_intel.refresh(delta_prices=delta_px)
        except Exception:  # noqa: BLE001
            log.exception("market_intel_job_failed")

    async def _check_stuck_and_alert(self, states=None, priced: int | None = None) -> list[str]:
        """Detect if the trading engine is stuck or idle (stale feeds, failing jobs, or no trades for too long)
        and send periodic Telegram alerts so the owner can review in real time."""
        import time as _t
        from collections import Counter
        now_ts = _t.time()
        issues: list[str] = []

        if states is not None and len(states) > 0 and priced == 0:
            issues.append("No symbols have a live price (feed disconnected or empty)")
        if getattr(settings, "delta_only_mode", False) and getattr(settings, "delta_ws_enabled", True):
            dws = getattr(self, "delta_ws", None)
            if dws is not None and not getattr(dws, "connected", True):
                issues.append("Delta WebSocket is disconnected")
        elif getattr(settings, "binance_klines_enabled", True) and self.klines.last_success is not None:
            age_s = (datetime.now(UTC) - self.klines.last_success).total_seconds()
            if age_s > 600:
                issues.append(f"Binance klines stale ({age_s / 60:.0f}m old)")

        if settings.swing_enabled:
            if self._swing_scan_errors >= 2:
                issues.append(f"Swing scan failing ({self._swing_scan_errors} consecutive errors)")
            elif self._swing_scan_last_ok is not None:
                stale_s = now_ts - self._swing_scan_last_ok
                if stale_s > max(3 * settings.swing_scan_seconds, 1800):
                    issues.append(f"Swing scan stalled ({stale_s / 60:.0f}m since last run)")

        if settings.paper_trading_enabled:
            if self._paper_tick_errors >= 3:
                issues.append(f"Paper trading tick failing ({self._paper_tick_errors} consecutive errors)")
            elif self._paper_tick_last_ok is not None:
                stale_s = now_ts - self._paper_tick_last_ok
                if stale_s > max(6 * settings.paper_tick_interval_seconds, 600):
                    issues.append(f"Paper trading tick stalled ({stale_s / 60:.0f}m since last run)")

        skip_summary = ""
        if settings.paper_trading_enabled and settings.watchdog_no_trade_hours > 0:
            try:
                async with AsyncSessionFactory() as session:
                    repo = Repository(session)
                    cycle = await repo.get_running_cycle()
                    if cycle is not None:
                        open_pos = await repo.get_open_positions(cycle.id)
                        if not open_pos:
                            trades = await repo.get_cycle_trades(cycle.id, limit=20)
                            times = [t.opened_at for t in trades if getattr(t, "opened_at", None) is not None]
                            last_open = max(times) if times else getattr(cycle, "started_at", None)
                            if last_open is not None:
                                last_open_naive = last_open.replace(tzinfo=None) if last_open.tzinfo else last_open
                                idle_h = (datetime.now(UTC).replace(tzinfo=None) - last_open_naive).total_seconds() / 3600.0
                                if idle_h >= settings.watchdog_no_trade_hours:
                                    issues.append(f"No trades opened in {idle_h:.1f}h (0 open positions)")
                                    sigs = await repo.crypto_signals_between(1, 0)
                                    sw = [s for s in sigs if str(getattr(s, "signal_type", "")).startswith("swing_")]
                                    if sw:
                                        reasons = Counter((getattr(s, "skip_reason", "") or "taken") for s in sw)
                                        top = ", ".join(f"{k}: {v}" for k, v in reasons.most_common(4))
                                        skip_summary = f"Last 24h swing signals ({len(sw)}): {top}"
                                    else:
                                        skip_summary = "Last 24h swing signals: 0 fired"
            except Exception as e:  # noqa: BLE001
                log.warning("watchdog_db_check_failed", error=str(e)[:120])

        if issues:
            log.warning("watchdog_stuck", issues=issues)
            interval_s = max(60, int(settings.watchdog_alert_interval_minutes) * 60)
            if settings.watchdog_telegram_enabled and (now_ts - self._watchdog_last_alert_at >= interval_s):
                reg = self._regime_now or {}
                reg_line = ""
                if reg.get("btc_vol_rank") is not None:
                    reg_line = (f"\nRegime: BTC vol rank <b>{reg['btc_vol_rank']:.2f}</b> "
                                f"(max {settings.swing_regime_vol_rank_max:.2f})"
                                + (f" · BTC trend <b>{reg['btc_trend']}</b>" if reg.get("btc_trend") else ""))
                mi = getattr(self, "market_intel", None)
                mi_latest = mi.latest if mi is not None else {}
                mi_line = ""
                if mi_latest:
                    parts = []
                    fg = mi_latest.get("fear_greed") or {}
                    if fg.get("value") is not None:
                        parts.append(f"F&G {fg['value']} ({fg.get('label', '')})")
                    btc_b = (mi_latest.get("binance") or {}).get("BTCUSDT") or {}
                    if btc_b.get("long_short_ratio"):
                        parts.append(f"BTC L/S {btc_b['long_short_ratio']:.2f}")
                    if btc_b.get("taker_buy_sell_ratio"):
                        parts.append(f"Taker B/S {btc_b['taker_buy_sell_ratio']:.2f}")
                    if parts:
                        mi_line = "\nIntel: " + " · ".join(parts)
                msg = (
                    "⚠️ <b>Engine Watchdog: System Stuck / Idle</b>\n"
                    + "\n".join(f"• {i}" for i in issues)
                    + (f"\n{skip_summary}" if skip_summary else "")
                    + reg_line
                    + mi_line
                )
                try:
                    await self.notifier.send_text(msg, parse_mode=ParseMode.HTML)
                    self._watchdog_last_alert_at = now_ts
                    self._watchdog_was_stuck = True
                except Exception:  # noqa: BLE001
                    pass
        elif self._watchdog_was_stuck:
            self._watchdog_was_stuck = False
            self._watchdog_last_alert_at = 0.0
            if settings.watchdog_telegram_enabled:
                try:
                    await self.notifier.send_text("✅ <b>Engine Watchdog: Recovered</b>\nTrading loop and feeds are healthy.",
                                                  parse_mode=ParseMode.HTML)
                except Exception:  # noqa: BLE001
                    pass
        return issues

    async def _heartbeat_job(self) -> None:
        # Symbols carrying a live price, not symbols merely on the watchlist:
        # a watchlist entry no feed has answered for is the failure this line
        # exists to make visible.
        states = await self.crypto_store.get_all()
        priced = sum(1 for st in states if st.current_price > 0)
        log.info(
            "heartbeat",
            symbols_tracked=len(states),
            symbols_priced=priced,
            klines_host=self.klines.host or "none",
            klines_last_success=(self.klines.last_success.isoformat()
                                 if self.klines.last_success else None),
            coindcx_failures=self.coindcx._consecutive_failures,
            coingecko_failures=self.coingecko._consecutive_failures,
        )
        await self._check_stuck_and_alert(states=states, priced=priced)

    async def _crypto_analysis_job(self) -> None:
        """Run crypto signal detection across all symbols in the watchlist."""
        try:
            async with AsyncSessionFactory() as session:
                repo = Repository(session)
                scfg = await repo.get_strategy_config()
                pcfg = await repo.get_paper_config()

            states = await self.crypto_store.get_all()
            self._maybe_trigger_monitor(states)
            from scheduler import pipeline
            priced = sum(1 for st in states if st.current_price > 0)
            if priced < len(states):
                pipeline.no_setup(f"{len(states) - priced} coin(s) have no price yet")
            try:
                await self._analyse_states(states, scfg, pcfg)
            finally:
                pipeline.end_scan(priced)
        except Exception:
            log.exception("crypto_analysis_job_failed")

    async def _analyse_states(self, states, scfg, pcfg) -> None:
        """Run the detectors over every priced coin and hand on what fires."""
        try:
            btc_state = next(
                (s for s in states if s.symbol.lower() in ("btcusdt", "btc") or getattr(s, "base_asset", "").upper() == "BTC"),
                None,
            )
            for state in states:
                if state.current_price <= 0:
                    continue

                signals = self.crypto_engine.process(state, btc_state=btc_state)
                for sig in signals:
                    if (settings.crypto_min_confidence > 0
                            and sig.confidence < settings.crypto_min_confidence):
                        log.info("crypto_signal_below_min_confidence", symbol=sig.symbol,
                                 type=sig.signal_type, confidence=sig.confidence,
                                 threshold=settings.crypto_min_confidence)
                        self.crypto_engine.forget(sig)
                        continue

                    if settings.mirror_review_enabled:
                        await self._handle_mirror_candidates(sig, state, states, scfg, pcfg)
                        continue

                    # Groq AI Pre-Signal Sanity Review.
                    #
                    # A voice with weight, not a veto. A ±0.04 nudge was too
                    # quiet to matter — it called a 43% gold target
                    # "mathematically impossible" and the signal published
                    # anyway. A hard veto is the other extreme: one model's
                    # bad call would silently kill good setups with no trace
                    # in the numbers. So a REJECT costs real confidence and
                    # the ordinary threshold decides, which keeps every
                    # decision in one place and visible in the logs.
                    if (self.groq_sentinel.is_available and settings.groq_signal_review_enabled
                            and _family_may_trade(sig)):
                        news, briefing_id = await self._news_context(sig.symbol)
                        delta, ai_summary, verdict = (
                            await self.groq_sentinel.review_signal_candidate(
                                sig, state, model=scfg.groq_model, book=states, news=news)
                        )
                        if verdict in ("REJECT", "HARD_VETO"):
                            delta = -abs(settings.groq_reject_penalty)
                        elif verdict == "CAUTION":
                            delta = min(delta, -settings.groq_caution_min_penalty)
                        if ai_summary:
                            sig.ai_review = ai_summary
                        try:
                            async with AsyncSessionFactory() as s2:
                                await Repository(s2).save_review(
                                    "pre", sig.symbol, signal_type=sig.signal_type,
                                    verdict=verdict, summary=ai_summary,
                                    factors=self.groq_sentinel.last_factors,
                                    confidence_delta=delta,
                                    model=self.groq_sentinel.last_model or "no_answer",
                                    latency_ms=self.groq_sentinel.last_latency_ms,
                                    briefing_id=briefing_id, news_context=news,
                                    **self._review_extras(state))
                        except Exception:
                            log.debug("pre_review_not_saved", symbol=sig.symbol)

                        # Hard Veto: AI detected funding squeeze, news trap, or structural conflict
                        if verdict in ("REJECT", "HARD_VETO"):
                            log.info("crypto_signal_hard_vetoed_by_ai",
                                     symbol=sig.symbol, type=sig.signal_type,
                                     verdict=verdict, reason=ai_summary)
                            sig.veto_reason = f"AI Hard Veto: {ai_summary}"
                            await self._log_signal(sig, suppressed_by="ai_hard_veto", veto_reason=sig.veto_reason)
                            self.crypto_engine.forget(sig)
                            continue

                        before = sig.confidence
                        sig.confidence = max(0.50, min(0.95, round(before + delta, 4)))
                        if (settings.crypto_min_confidence > 0
                                and sig.confidence < settings.crypto_min_confidence):
                            log.info("crypto_signal_dropped_after_ai_review",
                                     symbol=sig.symbol, type=sig.signal_type,
                                     verdict=verdict, confidence_before=before,
                                     confidence_after=sig.confidence,
                                     threshold=settings.crypto_min_confidence,
                                     reason=ai_summary)
                            sig.veto_reason = f"AI Caution: {ai_summary}"
                            await self._log_signal(sig, suppressed_by="ai_review", veto_reason=sig.veto_reason)
                            self.crypto_engine.forget(sig)
                            continue

                    msg = format_crypto_signal(sig)
                    if _signal_alert_due(sig):
                        await self.notifier.send_text(msg, parse_mode=ParseMode.HTML)

                    # Set before queuing: _paper_trading_job writes its
                    # decision back onto this exact row (opened, or skipped
                    # and why), which is what lets the Signals page explain
                    # "why no trade" per signal instead of a silent card.
                    sig.log_id = await self._log_signal(sig)

                    if pcfg.enabled:
                        self._pending_paper_signals.append((sig, state))
                    else:
                        await self._mark_skipped(sig.log_id, "paper_trading_off")

                    log.info(
                        "crypto_signal_fired",
                        symbol=sig.symbol,
                        type=sig.signal_type,
                        direction=sig.direction,
                        price=sig.current_price,
                        confidence=sig.confidence,
                    )
        except Exception:
            log.exception("crypto_analysis_job_failed")

    async def _news_sentiment_job(self) -> None:
        """
        Turn the scored headlines the news scorer posts into sentiment_score.

        Every five minutes: read the last twelve hours of headlines, weight
        each by confidence, source and age, and set each followed symbol's
        score from its own news plus half the macro news. A quiet feed decays
        to zero by itself. Also notes confident high-impact headlines, which
        the paper tick treats as a blackout.

        Stands down when CryptoPanic is configured, so two jobs never write
        the same field.
        """
        if not settings.news_sentiment_enabled or settings.cryptopanic_auth_token:
            return
        from analysis.event_calendar import news_events
        from analysis.news_sentiment import WINDOW_HOURS, per_symbol
        from collectors.hermes import HIGH_IMPACT

        try:
            async with AsyncSessionFactory() as session:
                rows = await Repository(session).news_sentiment_since(WINDOW_HOURS)
            now = datetime.now(UTC).replace(tzinfo=None)
            symbols = await self.crypto_store.get_symbols()
            scores = per_symbol(rows, symbols, now)
            for sym, (score, count) in scores.items():
                await self.crypto_store.set_sentiment(sym, score, count)
            self._news_events = news_events(rows, now, HIGH_IMPACT)
            log.info("news_sentiment_updated", headlines=len(rows),
                     scores={s: round(v[0], 3) for s, v in scores.items()},
                     high_impact=len(self._news_events))
        except Exception:
            log.exception("news_sentiment_job_failed")

    async def _llm_check_headlines(self, items: list[dict]) -> None:
        """One batched LLM check of the FinBERT-scored headlines that could pause trading (see headline_rules)."""
        from analysis.headline_rules import REVIEW_SYSTEM, apply_review, needs_review
        from collectors.hermes import EVENT_TYPES, HIGH_IMPACT
        from collectors.llm_client import ask_json
        flagged = [it for it in items if needs_review(it, HIGH_IMPACT)][:30]
        if not flagged:
            return
        user = "\n".join(f"{k + 1}. [{it.get('source')}] {it.get('headline')}" for k, it in enumerate(flagged))
        try:
            reply = await ask_json("news_scoring", REVIEW_SYSTEM.format(types=", ".join(EVENT_TYPES)), user,
                                   max_tokens=80 * len(flagged) + 100, temperature=0.0, timeout=30.0)
            n = apply_review(flagged, (reply.data or {}).get("items") if reply else [], EVENT_TYPES)
            log.info("headlines_llm_checked", flagged=len(flagged), checked=n, served_by=reply.served_by if reply else "")
        except Exception as exc:  # noqa: BLE001 - FinBERT's score stands
            log.warning("headlines_llm_check_failed", error=str(exc)[:140])

    async def _hermes_rss_job(self) -> None:
        """Fetch RSS feeds and score new headlines."""
        if not settings.news_sentiment_enabled:
            return

        from collectors.hermes import fetch_feeds, set_watchlist, EVENT_TYPES
        from collectors.llm_client import ask_json
        from storage.repository import Repository
        from storage.models import NewsSentiment
        from storage.database import AsyncSessionFactory
        from sqlalchemy import select

        try:
            symbols = await self.crypto_store.get_symbols()
            set_watchlist(symbols)

            batch = await fetch_feeds()
            if not batch.headlines:
                return

            # Exclude already processed headlines
            new_headlines = []
            async with AsyncSessionFactory() as session:
                for headline in batch.headlines:
                    existing = await session.execute(
                        select(NewsSentiment).where(NewsSentiment.external_id == headline.external_id).limit(1)
                    )
                    if existing.scalar_one_or_none() is None:
                        new_headlines.append(headline)

            if not new_headlines:
                return
            if settings.headline_dedupe_enabled:                # AI plan step 5: same story from many feeds
                await self._mark_headline_duplicates(new_headlines)

            SYSTEM_PROMPT = (
                "Score a news headline for a crypto trading desk. One headline, one JSON "
                "object, nothing else.\n\n"
                "score: -1.0 to 1.0, how this moves risk assets. A rate HIKE is negative. "
                "A rate CUT is positive. War and tariffs are negative. ETF inflows and "
                "adoption are positive. An exchange hack is negative.\n\n"
                "confidence: 0.0 to 1.0. Be honest. A vague headline about 'experts "
                "predicting' deserves 0.1, a stated Fed decision deserves 0.9.\n\n"
                "Most headlines are noise. Price-prediction pieces, opinion, 'what to "
                "watch', anything about a token nobody trades — score those 0.0 with "
                "event_type 'noise'. A scorer that finds meaning in everything is a "
                "scorer nobody can act on.\n\n"
                f"event_type, use only these: {', '.join(EVENT_TYPES)}\n\n"
                "symbol: which coin this is about, or 'all' if it affects the whole market.\n\n"
                'JSON only: {"score": 0.0, "confidence": 0.0, "event_type": "noise", "symbol": "all"}'
            )

            scored_items = []
            # AI plan step 6: our own triage model on the dedupe step's vectors (no extra call); FinBERT + rules on the
            # Space when any vector is missing, Groq after that
            from analysis import headline_triage
            if (settings.headline_triage_enabled and new_headlines and headline_triage.load() is not None
                    and all(getattr(h, "vec", None) for h in new_headlines)):
                for headline in new_headlines:
                    r = headline_triage.classify(headline.vec, headline.headline)
                    headline.score, headline.confidence = r["score"], r["confidence"]
                    headline.event_type, headline.symbol = r["event_type"], r["symbol"]
                    headline.model = "triage-v1 (bge-small + linear)"
                    scored_items.append(headline.as_payload())
                log.info("headlines_scored_by_triage", n=len(scored_items),
                         relevant=sum(1 for x in scored_items if x["event_type"] != "noise"))
                new_headlines = []
                await self._llm_check_headlines([x for x in scored_items if not x.get("duplicate_of")])
            from collectors import hf_space
            if new_headlines and hf_space.configured():
                try:
                    from analysis.headline_rules import combine
                    probs = await hf_space.classify([h.headline for h in new_headlines])
                    for headline, p in zip(new_headlines, probs, strict=True):
                        r = combine(p, headline.headline)
                        headline.score, headline.confidence = r["score"], r["confidence"]
                        headline.event_type, headline.symbol = r["event_type"], r["symbol"]
                        headline.model = "hf/finbert+rules"
                        scored_items.append(headline.as_payload())
                    new_headlines = []
                    log.info("headlines_scored_by_space", n=len(scored_items))
                    await self._llm_check_headlines([x for x in scored_items if not x.get("duplicate_of")])
                except Exception as exc:
                    log.warning("hf_space_classify_failed", error=str(exc)[:160], fallback="llm")
                    scored_items = []
            for headline in new_headlines:
                if headline.duplicate_of:                       # a repeat: stored for the count, never an LLM call
                    headline.model = "duplicate"
                    scored_items.append(headline.as_payload())
                    continue
                try:
                    reply = await ask_json("news_scoring", SYSTEM_PROMPT,
                                           f"{headline.source}: {headline.headline}",
                                           max_tokens=300, temperature=0.0, timeout=30.0)
                    if not reply:
                        continue
                        
                    headline.score = max(-1.0, min(1.0, float(reply.data.get("score") or 0.0)))
                    headline.confidence = max(0.0, min(1.0, float(reply.data.get("confidence") or 0.0)))
                    event = str(reply.data.get("event_type") or "").strip().lower()
                    headline.event_type = event if event in EVENT_TYPES else "noise"
                    headline.symbol = str(reply.data.get("symbol") or "all").lower()
                    headline.model = reply.served_by
                    
                    scored_items.append(headline.as_payload())
                except Exception as exc:
                    log.warning("hermes_score_failed", error=str(exc)[:140])

            if scored_items:
                async with AsyncSessionFactory() as session:
                    repo = Repository(session)
                    accepted, duplicates = await repo.ingest_news_sentiment(scored_items)
                    log.info("hermes_rss_job_completed", scored=len(scored_items), accepted=accepted, duplicates=duplicates)

        except Exception:
            log.exception("hermes_rss_job_failed")

    async def _embed(self, texts: list[str]) -> list | None:
        """Our HF Space's sentence vectors, 64 at a time; None when the Space is not set up or did not answer for all."""
        from collectors import hf_space
        if not texts or not hf_space.configured():
            return None
        out: list = []
        for i in range(0, len(texts), 64):
            out += await hf_space.embed(texts[i:i + 64])
        return out if len(out) == len(texts) else None

    async def _mark_headline_duplicates(self, headlines) -> int:
        """Set duplicate_of on repeats of a story from the last window (AI plan step 5). Meaning comes from the HF Space's
        embeddings; when it cannot embed, exact text. After a restart the window's originals are embedded once from
        the database. Never raises: dedupe failing must never stop a headline."""
        import math

        from analysis.headline_dedupe import RecentHeadlines, mark_duplicates, unit
        now = datetime.now(UTC).replace(tzinfo=None)
        recent = getattr(self, "_recent_heads", None)
        if recent is None or recent.threshold != settings.headline_dedupe_threshold:
            recent = self._recent_heads = RecentHeadlines(settings.headline_dedupe_threshold,
                                                          settings.headline_dedupe_window_hours)
        vectors = None
        try:
            if not recent.warmed:
                recent.warmed = True
                async with AsyncSessionFactory() as session:
                    rows = await Repository(session).news_sentiment_since(int(math.ceil(recent.window_hours)), limit=400)
                rows = [r for r in rows if r.headline and not (r.source or "").startswith("web_briefing")][::-1]
                try:
                    past = await self._embed([r.headline for r in rows])
                except Exception as e:  # noqa: BLE001 - exact-text matching still works for these
                    log.warning("headline_dedupe_warmup_embed_failed", error=str(e)[:120])
                    past = None
                for r, v in zip(rows, past or [None] * len(rows)):
                    recent.add(r.external_id, r.headline, unit(v) if v else None, r.published_at)
            vectors = await self._embed([h.headline for h in headlines])
        except Exception as e:  # noqa: BLE001
            log.warning("headline_dedupe_embed_failed", error=str(e)[:120], fallback="exact text")
        for h, v in zip(headlines, vectors or []):
            h.vec = v                                   # the triage model (step 6) reads the same vectors
        try:
            n = mark_duplicates(headlines, vectors, recent, now)
        except Exception as e:  # noqa: BLE001
            log.warning("headline_dedupe_failed", error=str(e)[:120])
            return 0
        log.info("headlines_deduped", new=len(headlines), duplicates=n, by="meaning" if vectors else "exact text")
        return n

    _CATEGORY_TO_EVENT_TYPE = {
        "central_bank": "rate_decision", "inflation": "inflation_data", "jobs": "jobs_data",
        "geopolitics_war": "war", "sanctions": "war", "trade_tariffs": "tariff",
        "crypto_regulation": "regulation", "crypto_etf_flows": "etf_flow",
        "liquidations_funding": "liquidation", "exchange_hack_insolvency": "hack",
        "stablecoin": "hack", "corporate_treasury": "adoption",
    }

    def _schedule_monitor(self, minutes: float) -> None:
        """Book the next event-monitor run, replacing any already booked."""
        self.scheduler.add_job(
            self._event_monitor_job, "date",
            run_date=datetime.now(UTC) + timedelta(minutes=max(1.0, minutes)),
            id="event_monitor", replace_existing=True, max_instances=1)

    async def _event_monitor_job(self) -> None:
        """
        Adaptive world watch. Replaces the fixed 30-minute briefing.

        Each run: calendar context + the events already tracked go to Groq's
        web-search model, which reports new events (graded 1-5), updates and
        resolutions. The next run is booked from the biggest live event —
        about 45 minutes when calm, 5 during a level-5 shock, with jitter —
        and pulled forward to just after any scheduled release. A daily cap
        keeps it inside Groq's free tier. Shadow mode: nothing here changes a
        paper trade.
        """
        import hashlib

        from analysis.event_calendar import EVENTS_2026, calendar_text
        from analysis.event_monitor import (
            MONITOR_SYSTEM,
            ActiveEvent,
            active_window,
            monitor_model_role,
            monitor_prompt,
            next_delay_minutes,
            parse_monitor,
        )
        from collectors.llm_client import ask_json, chain_for
        from collectors.market_briefing import as_news_items

        now = datetime.now(UTC).replace(tzinfo=None)
        max_level = 0
        try:
            if not settings.event_monitor_enabled or not chain_for("briefing"):
                return
            from analysis.ai_gates import event_near
            if self._monitor_day != now.date():
                self._monitor_day, self._monitor_calls, self._monitor_release_calls = now.date(), 0, 0
            # 27 Oct 2026 (owner: "volatility is expected now, fed rates news ... try to fill news part"): a run near
            # a scheduled release (FOMC, CPI, jobs) has its own allowance, so a busy morning cannot leave the
            # monitor blind for the release itself
            release = event_near(now)
            used, cap = ((self._monitor_release_calls, settings.event_monitor_release_cap) if release
                         else (self._monitor_calls, settings.event_monitor_daily_cap))
            if used >= cap:
                log.info("event_monitor_daily_cap_reached", calls=used, release=release)
                return
            async with AsyncSessionFactory() as session:
                repo_ = Repository(session)
                rows = await repo_.recent_events(14)
                heads = await repo_.news_sentiment_since(6)
            legacy_active = [
                ActiveEvent(r.id, r.title, r.category, r.level_current, r.happened_at, r.direction)
                for r in rows if r.status == "active"]
            if settings.news_engine_enabled and settings.news_engine_feeds_monitor:
                # off by default (31 Oct 2026 review): these ids are news_events ids, not market_events ids, so the
                # monitor's "update by id" could hit the wrong row, and every central-bank item is level 3+, which
                # would run the monitor every 5 minutes and spend its 60-a-day cap
                from analysis.news.queries import active_news_events

                async with AsyncSessionFactory() as session:
                    legacy_active.extend(await active_news_events(session, now))
            active = active_window(legacy_active, now)
            max_level = max((e.level for e in active), default=0)
            # 18 Oct 2026: run only when something happened (most runs found nothing or got no answer)
            from analysis.ai_gates import btc_shock, event_near, fresh_news_count
            btc = await self.crypto_store.get("btcusdt")
            closes = [c.close for c in (btc.candles_1m if btc else [])]
            last_run = getattr(self, "_monitor_last_run", None)
            stale = last_run is None or (now - last_run).total_seconds() >= settings.event_monitor_max_quiet_minutes * 60
            reasons = [r for r, ok in (("release_near", event_near(now)), ("btc_shock", btc_shock(closes)),
                                       ("live_event", max_level >= 3),
                                       ("news", fresh_news_count(heads, last_run, now) >= 3),
                                       ("stale", stale))
                       if ok]
            if not reasons:
                log.info("event_monitor_skipped_quiet")
                return
            if release:
                self._monitor_release_calls += 1
            else:
                self._monitor_calls += 1
            self._monitor_last_run = now
            reply = await ask_json(monitor_model_role(max_level), MONITOR_SYSTEM,
                                   monitor_prompt(calendar_text(now), active),
                                   max_tokens=1800, temperature=0.2, timeout=90.0)
            self._monitor_failures = reply.failures[:4]
            if not reply or not isinstance(reply.data, dict):
                log.warning("event_monitor_no_answer", failures=reply.failures)
                return
            got = parse_monitor(reply.data, {e.id for e in active})
            news = []
            async with AsyncSessionFactory() as session:
                repo = Repository(session)
                for e in got["new"]:
                    key = "news:" + hashlib.sha256(e["title"].lower().encode()).hexdigest()[:24]
                    try:
                        when = datetime.fromisoformat(e["when"].replace("Z", "+00:00"))
                        when = when.astimezone(UTC).replace(tzinfo=None) if when.tzinfo else when
                    except ValueError:
                        when = now
                    await repo.upsert_event(key, title=e["title"], category=e["category"],
                                            level=e["level"], direction=e["direction"],
                                            source=e["source"], happened_at=when)
                    max_level = max(max_level, e["level"])
                    news.append({"headline": e["title"], "score": e["score"],
                                 "confidence": e["confidence"], "when": e["when"],
                                 "source": e["source"],
                                 "event_type": self._CATEGORY_TO_EVENT_TYPE.get(
                                     e["category"], "macro_other")})
                for u in got["updates"]:
                    await repo.update_event(u["id"], level=u["level"], note=u["note"])
                    if u["level"]:
                        max_level = max(max_level, u["level"])
                for rid in got["resolved"]:
                    await repo.update_event(rid, resolved=True)
                await repo.save_briefing(got["risk_tone"], got["summary"], news,
                                         reply.served_by, reply.latency_ms)
                if news:
                    await repo.ingest_news_sentiment(as_news_items(news, reply.served_by))
                self.latest_briefing = await repo.latest_briefing()
            log.info("event_monitor_ran", new=len(got["new"]), updates=len(got["updates"]),
                     resolved=len(got["resolved"]), max_level=max_level,
                     served_by=reply.served_by, calls_today=self._monitor_calls,
                     release_calls_today=self._monitor_release_calls)
        except Exception:
            log.exception("event_monitor_failed")
        finally:
            delay = next_delay_minutes(max_level)
            # Just after a scheduled release, look at what it did.
            for ev in EVENTS_2026:
                for after in (2, 15):
                    mins = (ev.at + timedelta(minutes=after) - now).total_seconds() / 60
                    if 0 < mins < delay:
                        delay = mins
            try:
                self._schedule_monitor(delay)
            except Exception:
                log.exception("event_monitor_reschedule_failed")

    async def _daily_trend_job(self) -> None:
        """
        Hourly: 60 daily candles per watchlist coin -> 20-day average on its
        state.

        One REST round trip per coin, fetched concurrently (bounded, same cap
        as the minute-candle poll in BinanceKlines.fetch) rather than one
        after another — each coin's daily bars are independent of every
        other's, so there is no ordering to preserve, and sequentially this
        job paid one round trip per watchlist coin back to back.
        """
        from analysis.daily_trend import sma
        try:
            states = await self.crypto_store.get_all()
            sem = asyncio.Semaphore(self.klines.FETCH_CONCURRENCY)

            async def _one(st) -> None:
                async with sem:
                    # Delta India first (owner 18 Oct: Delta is the default for all data), Binance if Delta has none
                    bars = await self.delta_market.fetch_candles(st.symbol, "1d", limit=61)
                    if bars:
                        day0 = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
                        closes = [b["close"] for b in bars if b["timestamp"] < day0]   # closed days only
                    else:
                        bars = await self.klines.fetch_candles(st.symbol, interval="1d", limit=60)
                        # The last daily bar is still forming; average closed days only.
                        closes = [b["close"] for b in (bars or [])][:-1]
                    st.daily_sma20 = sma(closes, 20)
                    st.daily_trend_at = datetime.now(UTC)
                    if st.daily_sma20 is None:
                        log.info("daily_trend_unavailable", symbol=st.symbol,
                                bars=len(bars or []))

            await asyncio.gather(*(_one(st) for st in states))
        except Exception:
            log.exception("daily_trend_job_failed")

    def _maybe_trigger_monitor(self, states) -> None:
        """A fast BTC move means something probably just happened: check now."""
        btc = next((s for s in states if s.symbol == "btcusdt"), None)
        if btc is None or len(btc.candles_1m) < 6:
            return
        a, b = btc.candles_1m[-6].close, btc.candles_1m[-1].close
        if a <= 0 or abs(b - a) / a < 0.012:
            return
        last = self._monitor_last_run
        now = datetime.now(UTC).replace(tzinfo=None)
        if last is not None and (now - last).total_seconds() < 300:
            return
        log.info("event_monitor_triggered_by_move", move_pct=round((b - a) / a * 100, 2))
        self._schedule_monitor(0)

    async def _event_evaluation_job(self) -> None:
        """
        Every 30 minutes: file scheduled releases as events, confirm each
        event's level from how far BTC actually moved in the 2 hours after it,
        and run the four shadow books on level 4-5 events once 6 hours of
        prices have followed.
        """
        from analysis.event_calendar import EVENTS_2026
        from analysis.event_monitor import (
            confirmed_level,
            max_abs_move,
            simulate_books,
        )

        now = datetime.now(UTC).replace(tzinfo=None)
        try:
            async with AsyncSessionFactory() as session:
                repo = Repository(session)
                for ev in EVENTS_2026:
                    if now - timedelta(days=14) <= ev.at <= now:
                        level = {"fomc": 5 if "projections" in ev.name else 4,
                                 "cpi": 4, "nfp": 4}.get(ev.kind, 3)
                        await repo.upsert_event(
                            f"sched:{ev.kind}:{ev.at.isoformat()}", title=ev.name,
                            category={"fomc": "central_bank", "cpi": "inflation",
                                      "nfp": "jobs"}.get(ev.kind, "inflation"),
                            level=level, source="scheduled", happened_at=ev.at)
                events = await repo.recent_events(14)
                if not events:
                    return
                points = await repo.price_points(["btcusdt", "ethusdt", "solusdt"], 14 * 24)
                btc = sorted(points.get("btcusdt", []))
                for e in events:
                    if e.level_confirmed is None and now - e.happened_at >= timedelta(hours=2):
                        move = max_abs_move(btc, e.happened_at)
                        if move is not None:
                            e.btc_move_2h_pct = round(move, 3)
                            e.level_confirmed = confirmed_level(move)
                    big = max(e.level_current or 0, e.level_confirmed or 0) >= 4
                    if big and not e.shadow_done and now - e.happened_at >= timedelta(hours=6):
                        level = max(e.level_current or 0, e.level_confirmed or 0)
                        paths = {s: sorted(p) for s, p in points.items()}
                        await repo.save_shadow(e.id, simulate_books(e.happened_at, level, paths))
                        log.info("event_shadow_books_saved", event_name=e.title[:60])
                await session.commit()
        except Exception:
            log.exception("event_evaluation_failed")

    async def _market_briefing_job(self) -> None:
        """
        Every 30 minutes: a web-searched briefing on world events from Groq.

        Stored, fed into news_sentiment as macro headlines (so it reaches the
        sentiment score and the trading pause), and handed to every reviewer.
        """
        from collectors.llm_client import Reply, chain_for
        from collectors.market_briefing import as_news_items, fetch_briefing

        if not settings.market_briefing_enabled or not chain_for("briefing"):
            return
        if _briefing_can_wait(self.latest_briefing, datetime.now(UTC), self._blackout(now_utc()) is not None):
            log.info("market_briefing_skipped_quiet")
            return
        # 18 Oct 2026: 75-95% of 1,800 stored briefings said "nothing new" - brief only when our feeds have
        # something since the last briefing, or a scheduled release is close
        from analysis.ai_gates import event_near, fresh_news_count
        try:
            now_n = datetime.now(UTC).replace(tzinfo=None)
            async with AsyncSessionFactory() as session:
                repo = Repository(session)
                last = self.latest_briefing or await repo.latest_briefing()
                rows = await repo.news_sentiment_since(12)
            since = getattr(last, "created_at", None)
            if not event_near(now_n) and fresh_news_count(rows, since, now_n) == 0:
                log.info("market_briefing_skipped_no_news", since=str(since)[:16])
                return
        except Exception as e:  # noqa: BLE001 - if the check fails, brief as before
            log.debug("briefing_gate_failed", error=str(e)[:120])
        try:
            got = await fetch_briefing()
            # fetch_briefing returns a Reply when no model answered, or a tuple
            # on success.  Alert the user on outage.
            if isinstance(got, Reply) or got is None:
                failures = getattr(got, "failures", []) if got else []
                if failures:
                    await self._alert_llm_outage("briefing", failures)
                return
            self._reset_llm_fail("briefing")
            tone, summary, events, model, latency = got
            async with AsyncSessionFactory() as session:
                repo = Repository(session)
                await repo.save_briefing(tone, summary, events, model, latency)
                if events:
                    await repo.ingest_news_sentiment(as_news_items(events, model))
                self.latest_briefing = await repo.latest_briefing()
        except Exception:
            log.exception("market_briefing_job_failed")

    async def _v2_shadow_job(self) -> None:
        """
        Every 5 minutes: run the v2 setups on fresh Binance frames for each
        crypto on the watchlist, record new candidates, and resolve the open
        ones with the backtest's own fill rules. Shadow only — nothing trades.

        One DB session to read every symbol's open rows, then step() for all
        seven symbols with no session open at all, then one DB session to
        write everything. The old version opened a session per symbol and
        held it — checked out from the pool, doing nothing — for the whole
        of that symbol's step() computation, seven times a run. On a remote
        database that starved every other page and job of a free connection;
        it is why this job's own 17-20s showed up as 1-4s pings everywhere.
        """
        if not settings.v2_shadow_enabled:
            return
        import pandas as pd

        from analysis.instruments import spec_for
        from analysis.v2_backtest import ExecConfig
        from analysis.v2_setups import V2Config
        from analysis.v2_shadow import step
        from collectors.v2_feed import fetch_frames, fetch_funding

        # 4h structure + 1h triggers (15m/5m lost -1640R across 4575 shadow trades)
        cfg = V2Config(session_filter=False, trigger_minutes=60, structure_minutes=240)
        ex = ExecConfig(entry_bars=6, time_stop_bars=48)
        now = pd.Timestamp.now("UTC").tz_localize(None)
        new_total = closed = 0
        try:
            symbols = [s for s in await self.crypto_store.get_symbols()
                       if spec_for(s).kind == "crypto"]

            async with AsyncSessionFactory() as session:
                open_by_symbol: dict[str, list] = {}
                for row in await Repository(session).open_v2_shadows():
                    open_by_symbol.setdefault(row.symbol, []).append(row)

            all_cands: list = []
            all_updates: list[tuple[int, dict]] = []
            for sym in symbols:
                frames = await fetch_frames(sym, intervals=("1h", "4h", "1d"))
                if frames["1h"].empty:
                    continue
                funding = await fetch_funding(sym)
                # CPU work; off the event loop so the paper tick and the web
                # pages never wait on it. No DB session is open while it runs.
                cands, updates = await asyncio.to_thread(
                    step, sym, frames, funding, open_by_symbol.get(sym, []), now, cfg, ex,
                    70, "1h", "4h")
                all_cands.extend(cands)
                all_updates.extend((u.row_id, u.fields) for u in updates)

            if all_cands or all_updates:
                async with AsyncSessionFactory() as session:
                    repo = Repository(session)
                    for row_id, fields in all_updates:
                        await repo.update_v2_shadow(row_id, commit=False, **fields)
                        closed += fields.get("status") == "closed"
                    new_total = await repo.save_v2_candidates(all_cands, commit=False)
                    await session.commit()
            log.info("v2_shadow_step", symbols=len(symbols), new=new_total, closed=closed)
        except Exception:
            log.exception("v2_shadow_failed")

    async def _v2_backtest_job(self) -> None:
        """
        Download the v2 test data from data.binance.vision and run the v2
        backtest — in a SEPARATE process, never inside the engine.

        The first version ran it in a worker thread of the engine itself.
        Two years of 5m bars for seven coins was more than the box's memory,
        the kernel killed the whole engine, systemd restarted it, the restart
        found no report and scheduled the test again: a restart every ~10
        minutes. Now the child runs at the lowest CPU priority with its OOM
        score raised to the maximum, so if memory runs out the kernel kills
        the test, not the engine; it has a time limit; and an attempt file
        stops any retry until the next daily slot.
        """
        if not settings.v2_backtest_enabled or self._v2_bt_state.get("running"):
            return
        import json
        import os
        import sys

        from analysis.instruments import spec_for

        out = Path(settings.v2_reports_dir)
        out.mkdir(parents=True, exist_ok=True)
        attempt = out / "backtest_v2_attempt.json"
        attempt.write_text(json.dumps({"started": datetime.now(UTC).isoformat()}))
        self._v2_bt_state = {"running": True, "started": datetime.now(UTC).isoformat(),
                             "stage": "downloading and testing"}
        symbols = [s.upper() for s in await self.crypto_store.get_symbols()
                   if spec_for(s).kind == "crypto"]

        def _sacrificial():
            # Runs in the child just before exec: lowest priority, first to
            # be killed on memory pressure. Raising one's own score needs no
            # privilege.
            os.nice(19)
            try:
                with open("/proc/self/oom_score_adj", "w") as fh:
                    fh.write("1000")
            except OSError:
                pass

        cmd = [sys.executable, "-m", "scripts.backtest_v2", "--latest",
               "--symbols", ",".join(symbols),
               "--root", settings.v2_lake_dir, "--reports", settings.v2_reports_dir]
        if settings.v2_backtest_years > 2.0:
            cmd.extend(["--total-years", str(settings.v2_backtest_years), "--chunk-years", "2.0"])
        else:
            cmd.extend(["--years", str(settings.v2_backtest_years)])
        if settings.v2_backtest_download:
            cmd.append("--download")
        if not settings.session_filter_enabled:
            cmd.append("--no-session")
        env = dict(os.environ, OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1",
                   MKL_NUM_THREADS="1")
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                preexec_fn=_sacrificial, env=env)
            try:
                output, _ = await asyncio.wait_for(
                    proc.communicate(), timeout=settings.v2_backtest_timeout_minutes * 60)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                raise RuntimeError(f"timed out after {settings.v2_backtest_timeout_minutes} min")
            tail = output.decode(errors="replace")[-1500:]
            if proc.returncode != 0:
                why = ("killed by the kernel (out of memory?)" if proc.returncode == -9
                       else f"exit code {proc.returncode}")
                raise RuntimeError(f"{why}: {tail[-300:]}")
            log.info("v2_backtest_done", output=tail[-600:])
            self._v2_bt_state = {"running": False, "finished": datetime.now(UTC).isoformat()}
        except Exception as exc:
            log.error("v2_backtest_failed", error=str(exc)[:400])
            self._v2_bt_state = {"running": False, "error": str(exc)[:300],
                                 "finished": datetime.now(UTC).isoformat()}

    async def _move_attribution_job(self) -> None:
        """
        Every hour: ask Groq why each watchlist coin moved and whether our
        signals were on the right side of it. Moves are computed here from
        stored prices; the model only explains them.
        """
        from analysis.move_attribution import (
            ATTRIBUTION_SYSTEM,
            build_prompt,
            coin_facts,
            parse_attribution,
            signals_digest,
            summarise_moves,
        )
        from collectors.llm_client import ask_json, chain_for
        from collectors.market_briefing import context_block

        if not settings.move_attribution_enabled or not chain_for("attribution"):
            return
        hours = settings.move_attribution_window_hours
        try:
            symbols = await self.crypto_store.get_symbols()
            async with AsyncSessionFactory() as session:
                repo = Repository(session)
                points = await repo.price_points(symbols, hours + 1)
                sigs = [s for s in await repo.crypto_signals_between(
                            1, include_suppressed=True, limit=200)
                        if s.timestamp and (datetime.now(UTC).replace(tzinfo=None)
                                            - s.timestamp).total_seconds() <= hours * 3600]
                headlines = await repo.news_sentiment_since(hours, limit=200)
                briefing = self.latest_briefing or await repo.latest_briefing()
            now = datetime.now(UTC).replace(tzinfo=None)
            moves = summarise_moves(points, now)
            if not moves:
                log.info("move_attribution_skipped", reason="no stored prices yet")
                return
            # 18 Oct 2026: explain only coins that really moved (>= 3% in 4 h), at most N runs a day
            from analysis.ai_gates import big_movers
            movers = big_movers(moves, settings.move_attribution_min_move_pct, settings.move_attribution_top_n)
            day = now.date()
            if getattr(self, "_attr_day", None) != day:
                self._attr_day, self._attr_runs = day, 0
            if not movers:
                log.info("move_attribution_skipped", reason="no coin moved enough")
                return
            if self._attr_runs >= settings.move_attribution_daily_cap:
                log.info("move_attribution_skipped", reason="daily cap reached")
                return
            self._attr_runs += 1
            keep = {m.symbol for m in movers} | {"btcusdt"}
            moves = [m for m in moves if m.symbol in keep]
            digest = signals_digest(sigs)
            news = context_block(briefing, headlines, "*", limit=20)
            btc = next((m for m in moves if m.symbol == "btcusdt"), None)
            facts = {}
            for m in moves:
                try:
                    facts[m.symbol] = coin_facts(await self.crypto_store.get(m.symbol), m, btc)
                except Exception:
                    facts[m.symbol] = {}
            reply = await ask_json("attribution", ATTRIBUTION_SYSTEM,
                                   build_prompt(moves, digest, news, hours, facts),
                                   max_tokens=3000, temperature=0.2, timeout=120.0)
            if not reply or not isinstance(reply.data, dict):
                log.warning("move_attribution_no_answer", failures=reply.failures)
                await self._alert_llm_outage("attribution", reply.failures if reply else [])
                return
            self._reset_llm_fail("attribution")
            result = parse_attribution(reply.data, {m.symbol for m in moves})
            # Why the web-search model was skipped, shown on the page.
            result["skipped"] = reply.failures[:4]
            move_rows = [dict(m.as_dict(), facts=facts.get(m.symbol, {})) for m in moves]
            async with AsyncSessionFactory() as session:
                await Repository(session).save_move_attribution(
                    window_hours=hours, briefing_id=briefing.id if briefing else 0,
                    moves=move_rows, signals=digest, result=result,
                    model=reply.served_by, latency_ms=reply.latency_ms)
            log.info("move_attribution_saved", coins=len(result["coins"]),
                     drivers=len(result["drivers"]), served_by=reply.served_by)
        except Exception:
            log.exception("move_attribution_job_failed")

    async def _research_precedent(self, name: str, at: datetime, level: int,
                                  symbols: list[str]) -> dict | None:
        """
        Steps A-C of analysis/event_precedent.py for one calendar event:
        find real historical precedent, measure our own Binance lake data
        for it, then synthesise. Returns None — never raises — whenever
        there is nothing usable to cache: zero real precedents found (the
        expected, correct outcome for a genuinely novel event), or none of
        the precedents found had measured market data behind them. Nothing
        is stored for a None; the next run tries fresh.
        """
        from analysis.event_precedent import (
            PRECEDENT_FIND_SYSTEM,
            PRECEDENT_SYNTH_SYSTEM,
            confidence_bucket,
            find_prompt,
            measure_window,
            parse_precedents,
            parse_synthesis,
            synth_prompt,
        )
        from collectors.llm_client import ask_json

        when = at.strftime("%A %d %B %Y, %H:%M UTC")
        try:
            found = await ask_json("event_precedent", PRECEDENT_FIND_SYSTEM,
                                   find_prompt(name, when), max_tokens=1200,
                                   temperature=0.2, timeout=90.0)
            if not found:
                log.info("event_precedent_no_answer", event_name=name, failures=found.failures)
                return None
            precedents = parse_precedents(found.data)
            if not precedents:
                log.info("event_precedent_none_found", event_name=name)
                return None

            measurements: dict[str, dict] = {}
            for p in precedents:
                try:
                    start = datetime.fromisoformat(p["start_date"])
                    end = datetime.fromisoformat(p["end_date"])
                except ValueError:
                    continue
                per_symbol = {}
                for sym in symbols:
                    m = await asyncio.to_thread(
                        measure_window, sym, start, end, settings.v2_lake_dir)
                    if m is not None:
                        per_symbol[sym] = m
                if per_symbol:
                    measurements[p["name"]] = per_symbol
            usable_precedents = [p for p in precedents if p["name"] in measurements]
            if not usable_precedents:
                log.info("event_precedent_no_usable_data", event_name=name,
                         precedents_found=len(precedents))
                return None

            synthesised = await ask_json("event_precedent", PRECEDENT_SYNTH_SYSTEM,
                                         synth_prompt(name, precedents, measurements),
                                         max_tokens=900, temperature=0.2, timeout=90.0)
            if not synthesised:
                log.info("event_precedent_synthesis_no_answer", event_name=name,
                         failures=synthesised.failures)
                return None
            result = parse_synthesis(synthesised.data, len(usable_precedents))
            log.info("event_precedent_saved", event_name=name, sample_size=result["sample_size"],
                     direction_bias=result["direction_bias"],
                     served_by=f"{found.served_by} / {synthesised.served_by}")
            return {
                "event_name": name, "event_at": at, "level": level,
                "precedents": precedents, "measurements": measurements,
                "direction_bias": result["direction_bias"],
                "typical_magnitude_pct": result["typical_magnitude_pct"],
                "typical_duration_days": result["typical_duration_days"],
                "sample_size": result["sample_size"], "summary": result["summary"],
                "confidence_real": confidence_bucket(usable_precedents),
                "model": f"{found.served_by} / {synthesised.served_by}",
                "latency_ms": found.latency_ms + synthesised.latency_ms,
            }
        except Exception:
            log.exception("event_precedent_research_failed", event_name=name)
            return None

    async def _event_precedent_job(self) -> None:
        """
        Every few hours: for calendar events coming up within the lookahead
        window, make sure there is cached precedent research for this exact
        occurrence (scheduler.runner._research_precedent), then refresh the
        small in-process cache analysis.event_precedent.current_brief()
        reads from — crypto_engine.process() runs on every tick and is
        synchronous, so the DB read has to have already happened.

        Genuinely rare: most runs find every candidate event already
        researched (or find none in the lookahead window at all) and do
        nothing but refresh the cache.
        """
        if not settings.event_precedent_enabled:
            return
        from collectors.llm_client import chain_for
        if not chain_for("event_precedent"):
            return
        from analysis.event_calendar import EVENTS_2026, calendar_context, upcoming
        now = datetime.now(UTC).replace(tzinfo=None)
        lookahead = settings.event_precedent_lookahead_days

        # EVENTS_2026 entries carry an exact timestamp, so they key cleanly
        # by name + date. calendar_context()'s recurring structural items
        # (rebalancing, expiry, the yearly list) do not carry a machine
        # date — only calendar_context() itself knows when they are near —
        # so they are keyed by name + year instead: still a fresh row each
        # time the item's date rolls around, at the coarser granularity
        # calendar_context() already operates at. Only level >= 3 items are
        # considered; the weekly/intraday ones (funding settlement, weekend
        # liquidity, the US market open) are too frequent for "precedent"
        # research to mean anything and would defeat "genuinely rare".
        candidates: dict[str, tuple[str, datetime, int]] = {}
        for ev in upcoming(now, days=lookahead, events=EVENTS_2026):
            level = {"fomc": 5, "cpi": 4, "nfp": 4}.get(ev.kind, 3)
            candidates[f"{ev.kind}:{ev.at.date().isoformat()}"] = (ev.name, ev.at, level)
        for item in calendar_context(now):
            if item.level >= 3:
                key = f"{item.name}:{now.year}"
                candidates.setdefault(key, (item.name, now, item.level))
        if not candidates:
            return
        try:
            async with AsyncSessionFactory() as session:
                repo = Repository(session)
                existing = {}
                for key in candidates:
                    row = await repo.get_event_precedent(key)
                    if row is not None:
                        existing[key] = row
            missing = {k: v for k, v in candidates.items() if k not in existing}
            symbols = list(await self.crypto_store.get_symbols())
            for key, (name, at, level) in missing.items():
                built = await self._research_precedent(name, at, level, symbols)
                if built is None:
                    continue
                async with AsyncSessionFactory() as session:
                    await Repository(session).save_event_precedent(event_key=key, **built)
                async with AsyncSessionFactory() as session:
                    row = await Repository(session).get_event_precedent(key)
                if row is not None:
                    existing[key] = row

            from analysis.event_precedent import brief_from_row, set_active_briefs
            set_active_briefs({key: brief_from_row(row, lookahead)
                               for key, row in existing.items()})
            log.info("event_precedent_job_done", candidates=len(candidates),
                     researched=len(missing), active=len(existing))
        except Exception:
            log.exception("event_precedent_job_failed")

    async def _news_context(self, symbol: str) -> tuple[str, int]:
        """(news paragraph for a reviewer, id of the briefing in it). Never raises."""
        from collectors.market_briefing import context_block
        try:
            async with AsyncSessionFactory() as session:
                repo = Repository(session)
                if self.latest_briefing is None:
                    self.latest_briefing = await repo.latest_briefing()
                headlines = await repo.news_sentiment_since(12, limit=200)
            b = self.latest_briefing
            return context_block(b, headlines, symbol), (b.id if b is not None else 0)
        except Exception:
            return "", 0

    def _profit_lock(self):
        from analysis.paper_trading import ProfitLock
        return ProfitLock(enabled=settings.profit_lock_enabled,
                          at_pct=settings.profit_lock_at_pct,
                          to_pct=settings.profit_lock_to_pct,
                          trail_pct=settings.profit_lock_trail_pct,
                          defers_to_trail=settings.profit_lock_defers_to_trail_enabled)

    def _protection_config(self):
        from analysis.protections import ProtectionConfig
        return ProtectionConfig(
            enabled=settings.protections_enabled,
            session_filter=settings.session_filter_enabled,
            session_start_utc=settings.session_start_utc,
            session_end_utc=settings.session_end_utc,
            weekdays_only=settings.session_weekdays_only,
            daily_loss_pct=settings.daily_loss_limit_pct,
            max_same_direction=settings.max_same_direction_positions,
        )

    def _review_extras(self, state) -> dict:
        """Market mood at review time, stored beside the verdict."""
        return {
            "sentiment_score": round(float(getattr(state, "sentiment_score", 0.0) or 0.0), 4),
            "fear_greed": int(self.fear_greed.value) if self.fear_greed else 0,
        }

    def _event_bias_for(self, event, states) -> dict:
        """
        The bull/bear bias for this event: Groq's answer once it arrives,
        the engine's news sentiment until then. Asks Groq once per event,
        in the background, so the paper tick never waits on a model.
        """
        from analysis.event_bias import from_sentiment
        key = f"{event.kind}:{event.name}:{event.at}"
        got = self._event_biases.get(key)
        if got is not None:
            return got
        if key not in self._event_bias_pending:
            self._event_bias_pending.add(key)
            asyncio.create_task(self._fetch_event_bias(key, event))
        scores = [st.sentiment_score for st in states.values()
                  if getattr(st, "sentiment_score", None) is not None]
        return from_sentiment(sum(scores) / len(scores) if scores else 0.0)

    async def _fetch_event_bias(self, key: str, event) -> None:
        from analysis.event_bias import SYSTEM, parse, prompt
        from collectors.llm_client import ask_json, chain_for
        try:
            if not chain_for("briefing"):
                return
            when = (event.at + timedelta(hours=5, minutes=30)).strftime("%d %b %H:%M")
            reply = await ask_json("briefing", SYSTEM, prompt(event.name, event.kind, when),
                                   max_tokens=900, temperature=0.2, timeout=60.0)
            got = parse(reply.data) if reply else None
            if got is not None:
                got["model"] = reply.served_by
                self._event_biases[key] = got
                log.info("event_bias", event_name=event.name, bias=got["bias"],
                         confidence=got["confidence"], reason=got["reason"][:160])
        except Exception:
            log.exception("event_bias_failed")
        finally:
            self._event_bias_pending.discard(key)

    def _blackout(self, now: datetime):
        """The event that forbids opening a trade right now, or None."""
        if not settings.event_blackout_enabled:
            return None
        from analysis.event_calendar import active_blackout
        naive = now.replace(tzinfo=None) if now.tzinfo else now
        return active_blackout(naive, extra=self._news_events)

    async def _crypto_news_job(self) -> None:
        """Poll CryptoPanic for news and compute global & coin-specific sentiment."""
        if not settings.cryptopanic_auth_token:
            return

        try:
            news_items = await self.cryptopanic.fetch()
            if not news_items:
                return

            headlines = [n.title for n in news_items]
            global_sentiment = self.sentiment.score(headlines)

            # Update overall sentiment
            await self.crypto_store.update_sentiment("ALL", global_sentiment, len(news_items))

            # Update coin-specific sentiment
            coin_headlines: dict[str, list[str]] = {}
            for item in news_items:
                for cur in item.currencies:
                    coin_headlines.setdefault(cur.upper(), []).append(item.title)

            for cur, titles in coin_headlines.items():
                cur_score = self.sentiment.score(titles)
                await self.crypto_store.update_sentiment(cur, cur_score, len(titles))

            log.info("crypto_news_sentiment_updated", global_score=global_sentiment,
                     items_analyzed=len(news_items))
        except Exception:
            log.exception("crypto_news_job_failed")

    async def _crypto_snapshot_job(self) -> None:
        """
        Save periodic crypto & commodity snapshots for ML training and backtesting.

        One commit for the whole watchlist, not one per coin. Each commit is a
        round trip to the database; on a remote database with real latency,
        ten sequential commits for ten rows was most of this job's 8-14s.
        """
        try:
            async with AsyncSessionFactory() as session:
                repo = Repository(session)
                for state in await self.crypto_store.get_all():
                    if state.current_price > 0:
                        await repo.save_crypto_snapshot(
                            symbol=state.symbol,
                            price=state.current_price,
                            volume_24h=state.volume_24h,
                            rsi_14=state.rsi_14,
                            macd_line=state.macd_line,
                            macd_signal=state.macd_signal,
                            bollinger_upper=state.bollinger_upper,
                            bollinger_lower=state.bollinger_lower,
                            atr_14=state.atr_14,
                            sentiment_score=state.sentiment_score,
                            commit=False,
                        )

                for cstate in await self.commodity_store.get_all():
                    if cstate.current_price > 0:
                        await repo.save_commodity_snapshot(
                            symbol=cstate.symbol,
                            price=cstate.current_price,
                            rsi_14=cstate.rsi_14,
                            atr_14=cstate.atr_14,
                            commit=False,
                        )
                await session.commit()
        except Exception:
            log.exception("crypto_snapshot_job_failed")

    async def _binance_oi_job(self) -> None:
        """Poll Binance Futures Open Interest for crypto perpetuals."""
        if getattr(settings, "delta_only_mode", False):
            return  # hold Binance
        if not getattr(settings, "binance_oi_enabled", True):
            return
        try:
            await self.oi_collector.fetch_all()
        except Exception:
            log.exception("binance_oi_job_failed")

    # ── Crypto watchlist (DB-backed) ────────────────────────────────────────

    async def _load_crypto_watchlist(self) -> None:
        """Load the watchlist from the DB, seeding a small default the first
        time the table is empty (e.g. a brand-new deploy)."""
        try:
            async with AsyncSessionFactory() as session:
                repo = Repository(session)
                symbols = await repo.seed_crypto_watchlist_if_empty(
                    settings.crypto_watchlist_seed.split(",")
                )
                existing = {s.lower() for s in symbols}
                for extra in (x.strip().lower() for x in (settings.swing_extra_symbols or "").split(",") if x.strip()):
                    if extra not in existing:
                        await repo.add_crypto_watchlist_symbol(extra)
                        symbols.append(extra)
                        existing.add(extra)
            await self.crypto_store.seed(symbols)
            log.info("crypto_watchlist_loaded", count=len(symbols))
        except Exception:
            log.exception("crypto_watchlist_load_failed")

    async def add_crypto_symbol(self, symbol: str) -> None:
        sym = symbol.strip().lower()
        async with AsyncSessionFactory() as session:
            repo = Repository(session)
            await repo.add_crypto_watchlist_symbol(sym)
        await self.crypto_store.add_symbol(sym)

    async def remove_crypto_symbol(self, symbol: str) -> None:
        sym = symbol.strip().lower()
        async with AsyncSessionFactory() as session:
            repo = Repository(session)
            await repo.remove_crypto_watchlist_symbol(sym)
        await self.crypto_store.remove_symbol(sym)

    def setup_jobs(self) -> None:
        # ── Always-on infrastructure jobs ────────────────────────────────────
        self.scheduler.add_job(
            self._cleanup_job,
            "interval",
            hours=6,
            id="db_cleanup",
        )
        # Every 15 minutes rather than hourly: the 30-minute horizon is the
        # shortest, and a label written an hour late is a row that spends an
        # hour looking unlabelled to anything reading the table.
        self.scheduler.add_job(
            self._label_snapshots_job,
            "interval",
            minutes=15,
            id="snapshot_labels",
            max_instances=1,
        )
        # Weekly, because the thing it measures moves on the scale of weeks.
        # Running it nightly would mostly re-measure the same fortnight and
        # invite reading noise as a change.
        self.scheduler.add_job(
            self._research_pass_job,
            "interval",
            days=7,
            id="research_pass",
            max_instances=1,
        )
        self.scheduler.add_job(
            self._heartbeat_job,
            "interval",
            minutes=10,
            id="heartbeat",
        )
        self.scheduler.add_job(
            self._market_intel_job,
            "interval",
            minutes=15,
            id="market_intel",
            max_instances=1,
            next_run_time=datetime.now(UTC) + timedelta(seconds=10),
        )
        # Paper trading simulator — dynamic tick job managed via database PaperTradingConfig
        self.scheduler.add_job(
            self._paper_trading_job,
            "interval",
            seconds=settings.paper_tick_interval_seconds,
            id="paper_trading_tick",
            max_instances=1,
            next_run_time=datetime.now(UTC) + timedelta(seconds=15),
        )

        self.scheduler.add_job(
            self._resolve_signal_outcomes_job,
            "interval",
            minutes=15,
            id="resolve_signal_outcomes",
            max_instances=1,
            next_run_time=datetime.now(UTC) + timedelta(minutes=2),
        )

        if settings.sentiment_feeds_enabled and not _binance_only():
            self.scheduler.add_job(
                self._refresh_sentiment_job,
                "interval",
                minutes=settings.fear_greed_refresh_minutes,
                id="sentiment_refresh",
                max_instances=1,
                next_run_time=datetime.now(UTC),
            )

        # Crypto & Commodities Interval Jobs
        self.scheduler.add_job(
            self._coindcx_job,
            "interval",
            seconds=settings.coindcx_poll_interval_seconds,
            id="coindcx_poll",
            max_instances=1,
            next_run_time=datetime.now(UTC),
        )
        self.scheduler.add_job(
            self._candle_refresh_job,
            "interval",
            seconds=3600,
            id="candle_refresh",
            max_instances=1,
            next_run_time=datetime.now(UTC) + timedelta(minutes=2),
        )
        self.scheduler.add_job(
            self._swing_outcomes_job,
            "interval",
            seconds=1800,
            id="swing_outcomes",
            max_instances=1,
            next_run_time=datetime.now(UTC) + timedelta(minutes=3),
        )
        self.scheduler.add_job(
            self._swing_scan_job,
            "interval",
            seconds=settings.swing_scan_seconds,
            id="swing_scan",
            max_instances=1,
            next_run_time=datetime.now(UTC) + timedelta(seconds=45),
        )
        self.scheduler.add_job(
            self._klines_job,
            "interval",
            seconds=settings.binance_klines_seconds,
            id="binance_klines",
            max_instances=1,
            next_run_time=datetime.now(UTC),
        )
        self.scheduler.add_job(
            self._coingecko_job,
            "interval",
            seconds=settings.coingecko_poll_interval_seconds,
            id="coingecko_poll",
            max_instances=1,
            next_run_time=datetime.now(UTC),
        )
        self.scheduler.add_job(
            self._crypto_analysis_job,
            "interval",
            seconds=60,
            id="crypto_analysis",
            max_instances=1,
            next_run_time=datetime.now(UTC),
        )
        # Mirror review's live re-review loop — same cadence as the
        # detectors themselves, since it exists to react to the same market
        # ticks. A no-op (returns immediately) while the feature is off or
        # nothing is being tracked.
        self.scheduler.add_job(
            self._mirror_review_job,
            "interval",
            seconds=60,
            id="mirror_review",
            max_instances=1,
            next_run_time=datetime.now(UTC) + timedelta(seconds=30),
        )
        self.scheduler.add_job(
            self._move_attribution_job,
            "interval",
            minutes=settings.move_attribution_minutes,
            id="move_attribution",
            max_instances=1,
            next_run_time=datetime.now(UTC) + timedelta(minutes=5),
        )
        # Genuinely rare — see the job's own docstring. Not latency-
        # sensitive at all, so a few hours between runs is more than
        # enough; the no-op case (nothing in the lookahead window, or
        # everything already researched) is the common one.
        if settings.event_precedent_enabled:
            self.scheduler.add_job(
                self._event_precedent_job,
                "interval",
                hours=4,
                id="event_precedent",
                max_instances=1,
                next_run_time=datetime.now(UTC) + timedelta(minutes=10),
            )
        if settings.event_monitor_enabled:
            # Self-scheduling: each run books the next one (adaptive timing).
            self._schedule_monitor(1)
        else:
            self.scheduler.add_job(
                self._market_briefing_job,
                "interval",
                minutes=settings.market_briefing_minutes,
                id="market_briefing",
                max_instances=1,
                next_run_time=datetime.now(UTC),
            )
        self.scheduler.add_job(
            self._daily_trend_job,
            "interval",
            minutes=60,
            id="daily_trend",
            max_instances=1,
            next_run_time=datetime.now(UTC) + timedelta(seconds=30),
        )
        self.scheduler.add_job(
            self._delta_reconcile_job, "interval", minutes=5, id="delta_reconcile", max_instances=1,
            next_run_time=datetime.now(UTC) + timedelta(seconds=90))
        self.scheduler.add_job(
            self._parity_job, "cron", hour=0, minute=40,     # after the 00:00 4h / 8h bars have been scanned
            id="parity_check", max_instances=1)
        self.scheduler.add_job(
            self._bracket_paper_job, "interval", minutes=2, id="bracket_paper", max_instances=1,
            next_run_time=datetime.now(UTC) + timedelta(seconds=75))
        self.scheduler.add_job(
            self._impulse_job, "interval", minutes=1, id="impulse", max_instances=1,
            next_run_time=datetime.now(UTC) + timedelta(minutes=2))
        self.scheduler.add_job(
            self._news_engine_job, "interval", minutes=5, id="news_engine", max_instances=1,
            next_run_time=datetime.now(UTC) + timedelta(minutes=3))
        self.scheduler.add_job(
            self._candidate_book_job, "interval", minutes=2, id="candidate_book", max_instances=1,
            next_run_time=datetime.now(UTC) + timedelta(seconds=105))
        self.scheduler.add_job(
            self._vol_paper_job, "interval", minutes=5, id="vol_paper", max_instances=1,
            next_run_time=datetime.now(UTC) + timedelta(seconds=95))
        self.scheduler.add_job(
            self._weekly_forward_report_job,
            "cron",
            day_of_week="mon",
            hour=3,
            minute=30,          # 09:00 IST
            id="weekly_forward_report",
            max_instances=1,
        )
        self.scheduler.add_job(
            self._v2_backtest_job,
            "cron",
            hour=settings.v2_backtest_hour_utc,
            minute=17,
            id="v2_backtest",
            max_instances=1,
        )
        reports = Path(settings.v2_reports_dir)
        if (not (reports / "backtest_v2_latest.json").exists()
                and not (reports / "backtest_v2_attempt.json").exists()):
            # First deploy: do not wait until tomorrow for the first answer.
            # Only once: if that attempt fails, the daily slot retries, never
            # a restart (that is how a crash turned into a restart loop).
            self.scheduler.add_job(
                self._v2_backtest_job, "date",
                run_date=datetime.now(UTC) + timedelta(minutes=3), id="v2_backtest_first")
        self.scheduler.add_job(
            self._v2_shadow_job,
            "interval",
            minutes=settings.v2_shadow_minutes,
            id="v2_shadow",
            max_instances=1,
            next_run_time=datetime.now(UTC) + timedelta(minutes=2),
        )
        self.scheduler.add_job(
            self._event_evaluation_job,
            "interval",
            minutes=30,
            id="event_evaluation",
            max_instances=1,
            next_run_time=datetime.now(UTC) + timedelta(minutes=3),
        )
        self.scheduler.add_job(
            self._news_sentiment_job,
            "interval",
            minutes=5,
            id="news_sentiment",
            max_instances=1,
            next_run_time=datetime.now(UTC),
        )
        self.scheduler.add_job(
            self._hermes_rss_job,
            "interval",
            minutes=5,
            id="hermes_rss",
            max_instances=1,
        )
        if not _binance_only():
            self.scheduler.add_job(
                self._crypto_news_job,
                "interval",
                seconds=settings.cryptopanic_poll_interval_seconds,
                id="crypto_news",
                max_instances=1,
                next_run_time=datetime.now(UTC),
            )
        self.scheduler.add_job(
            self._crypto_snapshot_job,
            "interval",
            seconds=settings.crypto_snapshot_interval_seconds,
            id="crypto_snapshot",
            max_instances=1,
        )
        if getattr(settings, "binance_oi_enabled", True) and not getattr(settings, "delta_only_mode", False):
            self.scheduler.add_job(
                self._binance_oi_job,
                "interval",
                seconds=120,
                id="binance_oi_poll",
                max_instances=1,
                next_run_time=datetime.now(UTC),
            )

    async def start(self) -> None:
        await self.notifier.verify()

        # Crypto watchlist lives in the DB — load/seed it before the WS collector
        # picks up symbols, so the very first connection already has the right set.
        await self._load_crypto_watchlist()
        # Settings saved on /settings, before anything is scheduled or started.
        await self.load_settings_overrides()

        # Measure before anything is scheduled, so every job is timed and a
        # stalled event loop can be traced to the job that stalled it.
        from scheduler import perf
        perf.instrument_scheduler(self.scheduler)
        self._ws_tasks.append(asyncio.create_task(perf.loop_monitor(), name="loop_monitor"))
        self._ws_tasks.append(asyncio.create_task(perf.db_ping_monitor(), name="db_ping"))
        self.setup_jobs()
        self.scheduler.start()

        # Launch continuous WebSocket tasks concurrently (non-blocking)
        self._sync_binance_ws()
        if getattr(settings, "delta_only_mode", False) and settings.delta_ws_enabled:
            self._ws_tasks.append(asyncio.create_task(self.delta_ws.run_forever(), name="delta_ws"))
            log.info("delta_ws_task_spawned")

        if self.collector_enabled.get("twelvedata_ws", True) and settings.twelvedata_api_key:
            task = asyncio.create_task(self.twelvedata_ws.run_forever(), name="twelvedata_ws")
            self._ws_tasks.append(task)
            log.info("twelvedata_ws_task_spawned")

        # Preload bundled historical candles into in-memory state store (zero-DB requirement)
        from collectors.historical_data_service import HistoricalDataService
        await HistoricalDataService.preload_states(self.crypto_store)

        crypto_count = await self.crypto_store.count()
        if getattr(settings, "delta_only_mode", False):
            sources = (f"Data: <b>Delta India only</b> — candles + marks every "
                       f"{settings.delta_klines_seconds}s for {crypto_count} symbols\n"
                       "Binance / CoinDCX / CoinGecko / Twelve Data: held off")
        elif settings.binance_only_mode:
            sources = (f"Data: <b>Binance only</b> — klines every "
                       f"{settings.binance_klines_seconds}s carry candles, depth and price "
                       f"for {crypto_count} symbols\n"
                       "CoinDCX, CoinGecko, Twelve Data and news feeds: off")
        else:
            sources = (f"Crypto: CoinDCX + CoinGecko {crypto_count}-symbol watchlist "
                       f"(poll every {settings.coindcx_poll_interval_seconds}s/"
                       f"{settings.coingecko_poll_interval_seconds}s)\n"
                       f"Commodities: Twelve Data "
                       f"({'active' if settings.twelvedata_api_key else 'no key'})\n"
                       f"News Sentiment: CryptoPanic "
                       f"({'active' if settings.cryptopanic_auth_token else 'no token'})")
        data_dir = Path(settings.v2_reports_dir).parent
        starts = _record_start(data_dir / "engine_starts.json")
        sha, subject = _code_version()
        # Real-time alerts: errors while running, and a crash report now if
        # the previous run died instead of stopping.
        from scheduler import alerts
        alerts.configure(data_dir)
        crashed = alerts.mark_running(sha)
        self._ws_tasks.append(asyncio.create_task(alerts.sender(
            lambda text: self.notifier.send_text(text, parse_mode=ParseMode.HTML)),
            name="alert_sender"))
        if crashed is not None:
            await self.notifier.send_text(alerts.crash_report(crashed),
                                          parse_mode=ParseMode.HTML)
        if _version_changed(data_dir / "engine_version.txt", sha):
            # A deploy: always say so, however soon after the last restart.
            # (Silencing restarts within the hour, to stop a crash loop's
            # spam, also silenced back-to-back deploys.)
            await self.notifier.send_text(
                f"🚀 <b>Deployed</b> <code>{sha}</code>: {subject}\n"
                f"{sources}\n"
                f"AI Sentinel: {'Active' if settings.groq_api_key else 'Disabled (no key)'}",
                parse_mode=ParseMode.HTML,
            )
        elif len(starts) <= 1:
            await self.notifier.send_text(
                "🪙 Crypto Signal Engine started.\n"
                f"{sources}\n"
                "Paper Trading: Active in background\n"
                f"AI Sentinel: {'Active' if settings.groq_api_key else 'Disabled (no key)'}",
                parse_mode=ParseMode.HTML,
            )
        elif len(starts) in (3, 10, 30) and crashed is not None:
            # A restart loop used to send this message every ten minutes for
            # hours. Now repeats inside an hour are silent, and a loop is
            # reported as the fault it is only if it actually crashed.
            await self.notifier.send_text(
                f"⚠️ Engine restarted {len(starts)} times in the last hour after crashing. "
                "Check <code>sudo journalctl -u crypto-engine -n 200</code> "
                "and <code>sudo dmesg | grep -i oom</code>.",
                parse_mode=ParseMode.HTML,
            )
        log.info("scheduler_started", crypto_symbols_count=crypto_count,
                 binance_only_mode=settings.binance_only_mode)

    def get_status(self) -> dict:
        return {
            "crypto": {
                "coindcx_consecutive_failures": self.coindcx._consecutive_failures,
                "coindcx_matched_symbols": len(self.coindcx.last_matched_symbols),
                "coingecko_consecutive_failures": self.coingecko._consecutive_failures,
                "binance_ws_connected": (self.binance_ws._running
                                        and self.binance_ws._consecutive_failures == 0),
                "binance_messages_received": self.binance_ws._total_messages_received,
                "delta_ws": self.delta_ws.status() if getattr(self, "delta_ws", None) else None,
                "signals_today": len(self.crypto_engine.get_recent_signals(24)),
                "sentiment_mode": self.sentiment._mode,
                "cryptopanic_token": bool(settings.cryptopanic_auth_token),
                "twelvedata_key": bool(settings.twelvedata_api_key),
            },
        }

    async def stop(self) -> None:
        self.scheduler.shutdown(wait=False)
        self.binance_ws.stop()
        if getattr(self, "delta_ws", None):
            self.delta_ws.stop()
        self.twelvedata_ws.stop()
        for task in self._ws_tasks:
            task.cancel()
        await self.notifier.send_text("Crypto signal engine stopped.")
        log.info("scheduler_stopped")
