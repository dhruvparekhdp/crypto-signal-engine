"""
Trade notes (owner, 18 Oct 2026, AI plan step 7): a short plain-English note when a swing trade opens (why it fired)
and when it closes (what happened, and what news came while it was open). It goes on the trade card and to Telegram.

The note is written ONLY from facts we hand over - the model is told to add nothing - and it never touches the trade:
it is written after the order is placed, in its own task, and a failed note is simply no note. One Gemini Flash-Lite
call per event (about 10 a day at most, inside the free 500).
"""
from __future__ import annotations

import json
from datetime import datetime

NOTE_SYSTEM = (
    "You write a short note for a trader's journal about one trade. Use ONLY the facts in the JSON you are given - "
    "never add prices, news, reasons or numbers that are not there, and never predict or advise. 2 or 3 plain "
    "sentences, at most 60 words, rupees as Rs, times as given. For an 'open' note say what fired and how the trade "
    "is set up (stop, target, leverage, risk). For a 'close' note say how it ended, the result in R and rupees, how "
    "long it ran, and mention the news only if some is listed.\n"
    'Reply with JSON only: {"note": "..."}'
)
MAX_CHARS = 420


def _pct(a: float, b: float) -> float:
    return round(abs(a - b) / a * 100, 2) if a else 0.0


def open_facts(pos, signal_type: str, timeframe: str, risk_pct: float, verdict=None, rating=None,
               live: bool = False) -> dict:
    """What the note may say about a new trade."""
    f = {"kind": "open", "coin": pos.symbol.upper(), "side": getattr(pos.side, "value", pos.side),
         "strategy": signal_type.removeprefix("swing_").replace("_", " "), "timeframe": timeframe,
         "entry": round(pos.entry_price, 6), "stop": round(pos.stop_price, 6),
         "stop_distance_pct": _pct(pos.entry_price, pos.stop_price), "target": round(pos.target_price, 6),
         "target_in_R": 3, "leverage": round(float(pos.leverage), 1), "risk_pct_of_wallet": round(risk_pct * 100, 2),
         "time_limit_days": 7, "also_on_live_delta": bool(live)}
    if verdict is not None and getattr(verdict, "btc_vol_rank", None) is not None:
        f["btc_volatility_rank"] = round(float(verdict.btc_vol_rank), 2)      # 0 calm .. 1 wild; trades need <= 0.67
    if rating:
        f["backtest_grade"] = rating.get("grade")
    return f


def close_facts(row, trade, headlines: list, now: datetime) -> dict:
    """What the note may say about a finished trade. `headlines`: (published_at, source, headline) during the trade."""
    risk = abs(row.entry_price - (row.initial_stop_price or row.stop_price))
    side = 1 if row.side == "long" else -1
    r = side * (trade.exit_price - row.entry_price) / risk if risk else 0.0
    opened = row.opened_at.replace(tzinfo=None) if row.opened_at.tzinfo else row.opened_at
    hours = max(0.0, ((now.replace(tzinfo=None) if now.tzinfo else now) - opened).total_seconds() / 3600)
    return {"kind": "close", "coin": row.symbol.upper(), "side": row.side,
            "strategy": str(row.signal_type or "").removeprefix("swing_").replace("_", " "),
            "how_it_ended": trade.reason.value, "entry": round(row.entry_price, 6),
            "exit": round(trade.exit_price, 6), "result_R": round(r, 2), "net_rupees": round(trade.net_pnl, 2),
            "ran_for_hours": round(hours, 1),
            "news_while_open": [f"{t:%d %b %H:%M} UTC {src}: {h}" for t, src, h in headlines[:5]]}


def clean_note(data: dict) -> str:
    """The model's note, trimmed; '' when there is nothing usable."""
    note = data.get("note") if isinstance(data, dict) else None
    if not isinstance(note, str):
        return ""
    note = " ".join(note.split())
    return note if len(note) <= MAX_CHARS else note[: MAX_CHARS - 1].rsplit(" ", 1)[0] + "…"


def format_template_note(facts: dict) -> str:
    """Deterministic 0-token trade note formatter (replaces Gemini prose call)."""
    kind = facts.get("kind")
    coin = facts.get("coin", "")
    side = facts.get("side", "")
    strat = facts.get("strategy", "")
    if kind == "open":
        tf = facts.get("timeframe", "")
        entry = facts.get("entry", 0)
        stop = facts.get("stop", 0)
        target = facts.get("target", 0)
        lev = facts.get("leverage", 1)
        risk = facts.get("risk_pct_of_wallet", 1.0)
        delta_txt = " (also live on Delta)" if facts.get("also_on_live_delta") else ""
        return clean_note({
            "note": (
                f"Opened {side} {coin} on {tf} ({strat}) at {entry} with {lev}x leverage{delta_txt}. "
                f"Stop at {stop} ({facts.get('stop_distance_pct', 0)}%), target {target} (3R), risking {risk}% of wallet."
            )
        })
    if kind == "close":
        how = facts.get("how_it_ended", "")
        r = facts.get("result_R", 0)
        rs = facts.get("net_rupees", 0)
        hrs = facts.get("ran_for_hours", 0)
        news = facts.get("news_while_open") or []
        news_txt = f" Headline while open: {news[0]}" if news else ""
        return clean_note({
            "note": (
                f"Closed {side} {coin} ({strat}) via {how} after {hrs}h at {facts.get('exit', 0)} "
                f"for {r:+}R (Rs {rs:+}).{news_txt}"
            )
        })
    return ""


async def write_note(facts: dict) -> tuple[str, str]:
    """(note, served_by); deterministic 0-token template."""
    note = format_template_note(facts)
    return (note, "template") if note else ("", "")
