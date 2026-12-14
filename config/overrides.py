"""
Settings the owner edits on /settings, stored in the database.

Precedence: database value > .env > code default. The database holds only
what was changed on the page; everything else keeps its .env or default.
`apply` writes the values onto the live `settings` object, so code that reads
`settings.x` at call time sees a change immediately. The few settings read
once at startup are marked `live=False`, and the page says "applies after
restart" for them rather than pretending.

The audit that led here (26 Sep): the collector switches lived only in
memory (lost on every restart), 8 of the 11 saved strategy settings were read
from .env instead of the database, and the "AI model" field was never used.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Field:
    key: str
    group: str
    label: str
    help: str
    kind: str = "bool"          # bool | int | float | choice | secret | str
    live: bool = True           # False: read once at startup
    lo: float | None = None
    hi: float | None = None
    choices: tuple = ()
    depends_on: dict | None = None


GROUPS = {
    "data": "Market data",
    "signals": "Signals",
    "exits": "Exits (profit lock)",
    "protect": "Protections",
    "ai": "AI",
    "v2": "v2 strategy",
    "delta": "Delta India (INR futures)",
    "storage": "Storage",
    "keys": "API keys",
    "news": "World news engine",
}

# Settings typed SecretStr on the pydantic model — coerce() must wrap the
# string in one before setattr, or pydantic rejects a plain str at assignment.
# Everything else of kind="secret" is a plain str field.
SECRET_STR_KEYS = frozenset({
    "groq_api_key", "openrouter_api_key", "gemini_api_key", "anthropic_api_key",
    "telegram_bot_token", "hf_api_token", "fmp_api_key", "fred_api_key", "acled_api_key",
})

FIELDS: tuple[Field, ...] = (
    # Market data
    Field("delta_only_mode", "data", "Delta India only (hold Binance live data)",
          "ON = all live candles, mark prices and swing bars from Delta Exchange India. "
          "Turns Binance klines/WS/OI, CoinDCX, CoinGecko and Twelve Data OFF. "
          "Paper signals still use the same strategies; only the venue changes.",
          kind="bool"),
    Field("delta_india_data_enabled", "data", "Delta India candles + marks",
          "Poll Delta India for 1m candles and mark prices. Forced on when Delta-only is on.",
          kind="bool"),
    Field("delta_klines_seconds", "data", "Delta candle poll (seconds)",
          "How often Delta candles are refreshed.", kind="int", lo=15, hi=300, live=False),
    Field("binance_only_mode", "data", "Binance only [turns off CoinDCX, CoinGecko, Twelve Data]",
          "Use Binance for all prices and candles. Ignored when Delta-only is on.",
          depends_on={"delta_only_mode": False}),
    Field("binance_klines_enabled", "data", "Binance candles",
          "Real 1-minute candles from Binance. Forced OFF when Delta-only is on.",
          depends_on={"delta_only_mode": False}),
    Field("binance_klines_seconds", "data", "Binance candle poll (seconds)",
          "How often Binance candles are refreshed.", kind="int", lo=15, hi=300, live=False,
          depends_on={"delta_only_mode": False}),
    Field("binance_ws_enabled", "data", "Binance live stream",
          "Tick-by-tick WebSocket. Forced OFF when Delta-only is on.",
          depends_on={"delta_only_mode": False}),
    Field("binance_oi_enabled", "data", "Open interest (Binance)",
          "Binance futures open interest. Forced OFF when Delta-only is on.", live=False,
          depends_on={"delta_only_mode": False}),
    Field("coindcx_enabled", "data", "CoinDCX prices",
          "INR exchange prices. Off when Delta-only or Binance-only is on.",
          depends_on={"delta_only_mode": False, "binance_only_mode": False}),
    Field("coingecko_enabled", "data", "CoinGecko prices",
          "Fallback prices. Off when Delta-only or Binance-only is on.",
          depends_on={"delta_only_mode": False, "binance_only_mode": False}),
    Field("twelvedata_enabled", "data", "Twelve Data (gold, silver, oil)",
          "Commodity prices. Off when Delta-only or Binance-only is on.",
          live=False, depends_on={"delta_only_mode": False, "binance_only_mode": False}),
    Field("news_sentiment_enabled", "data", "News sentiment",
          "Scored headlines feed the sentiment score and news pauses."),
    # Signals & Modes
    Field("intraday_leverage", "signals", "Intraday Leverage (5x - 15x)",
          "Leverage multiplier for intraday scalp mode (default 10x).",
          kind="float", lo=5.0, hi=15.0),
    Field("delivery_wallet_allocation_pct", "signals", "Delivery Wallet Allocation (5% - 10%)",
          "Maximum percentage of wallet allocated per delivery swing trade (default 8%).",
          kind="float", lo=5.0, hi=10.0),
    Field("max_concurrent_intraday", "signals", "Max Concurrent Intraday Trades",
          "Cap simultaneous active intraday positions to avoid correlated flash-wick drawdowns (default 3).",
          kind="int", lo=1, hi=5),
    Field("crypto_min_confidence", "signals",
          "Minimum confidence to generate a signal at all",
          "Signals below this are dropped before they ever fire or get shown anywhere. "
          "A fired signal can still fail the separate, usually higher, paper-trading floor "
          "under Paper trading below ('Minimum confidence to open a paper trade') — that is a "
          "second, stricter check, not a duplicate of this one. Lowering this alone does not "
          "make more signals turn into trades if that other floor is still above it.",
          kind="float", lo=0.5, hi=0.95),
    Field("high_conviction_only", "signals", "High conviction only",
          "Stricter scalp and conviction gates.", live=False),
    Field("daily_trend_filter_enabled", "signals", "Daily trend filter",
          "Drop signals against the daily SMA20 trend."),
    Field("crypto_volume_spike_enabled", "signals", "Volume spike signals", ""),
    Field("orderflow_enabled", "signals", "Order flow", "Use taker buy/sell flow."),
    Field("mirror_review_enabled", "signals", "Mirror review",
          "For every fired signal, also review the opposite direction. A candidate that "
          "isn't strong enough to open right away is tracked and re-reviewed as the market "
          "moves, instead of being decided once. Off keeps today's behaviour exactly.",
          live=False),
    Field("mirror_review_can_trade", "signals", "Mirror review: allow trading",
          "A candidate that wins its round queues a real paper trade. Off keeps mirror review "
          "watch-only: it still runs and its review trail still shows who would have won, but "
          "nothing opens. Has no effect unless Mirror review is also on.",
          live=False),
    Field("mirror_review_confidence_delta_threshold", "signals",
          "Mirror re-review: confidence move",
          "Re-review a tracked candidate only once its local confidence has moved this much.",
          kind="float", lo=0.01, hi=0.30, live=False),
    Field("mirror_review_min_elapsed_pct", "signals", "Mirror re-review: elapsed timeframe",
          "Re-review only once this fraction of the signal's own timeframe has passed.",
          kind="float", lo=0.05, hi=0.95, live=False),
    Field("mirror_review_max_rounds", "signals", "Mirror re-review: max rounds",
          "Hard cap on AI re-reviews per candidate after round 0.",
          kind="int", lo=0, hi=5, live=False),
    Field("mirror_target_jitter_pct", "signals", "Mirror target/stop jitter",
          "+/- range used to jitter the mirror candidate's target and stop away from an "
          "exact reflection of the original.", kind="float", lo=0.0, hi=0.50, live=False),
    # Exits
    Field("profit_lock_enabled", "exits", "Profit lock",
          "Your rule: once a trade is far enough in profit, lock a small win and trail tight."),
    Field("profit_lock_at_pct", "exits", "Lock when price has moved (%)",
          "In the trade's favour, from entry.", kind="float", lo=0.1, hi=5),
    Field("profit_lock_to_pct", "exits", "Lock the stop at (% beyond entry)",
          "Never less than fees + slippage (~0.19%), whatever is set here.",
          kind="float", lo=0.0, hi=5),
    Field("profit_lock_trail_pct", "exits", "Then trail behind the best price (%)",
          "0.15% is your SOL trade. Tighter = more small wins, more early exits.",
          kind="float", lo=0.05, hi=3),
    Field("profit_lock_defers_to_trail_enabled", "exits",
          "Profit lock: let the trail go first",
          "Off (default): profit lock usually arms before the trailing stop does, so it "
          "tightens the stop first on almost every winner and the trail's own 'ride to 2R' "
          "never gets a turn. On: profit lock waits until price is past the trail's own "
          "activation distance (with margin) before it touches the stop at all. Changes real "
          "trading behaviour — leave off unless you mean to let winners run further."),
    Field("premium_fills_book", "exits", "A premium deal fills the book",
          "When an open trade's target pays at least the % below on margin, open nothing "
          "else until it closes. Signals on the same tick are always taken best first."),
    Field("premium_roe_pct", "exits", "Premium deal: target pays at least (% on margin)",
          "50% at 25x is a 2% move, typical of a volatile coin.", kind="float", lo=5, hi=500),
    Field("swing_partial_tp_r", "exits", "Swing partial TP trigger (R)",
          "0 = off. Scale out partial position at this R-multiple and lock breakeven (default 2.0R).",
          kind="float", lo=0.0, hi=5.0),
    Field("swing_partial_tp_frac", "exits", "Swing partial TP close fraction",
          "Fraction of position closed at partial TP (0.1 to 0.9, default 0.5).",
          kind="float", lo=0.1, hi=0.9),
    Field("swing_breakeven_r", "exits", "Swing auto-breakeven trigger (R)",
          "0 = off. Move SL to breakeven + fees as soon as trade reaches this R-multiple (e.g. 0.85).",
          kind="float", lo=0.0, hi=3.0),
    Field("swing_retest_entry_pct", "exits", "Swing Limit-on-Retest pullback (frac of stop)",
          "0 = immediate market entry. >0 (e.g. 0.10) queues a limit order inside the bar for better fill.",
          kind="float", lo=0.0, hi=0.4),
    Field("swing_retest_ttl_minutes", "exits", "Swing Limit-on-Retest TTL (minutes)",
          "How long a pending Limit-on-Retest entry waits before expiring.",
          kind="int", lo=15, hi=480),
    Field("swing_grid_enabled", "signals", "Bounded Futures Grid (Low-ADX Chop)",
          "Run a bounded range grid on liquid pairs when daily ADX < max, with hard outer SL."),
    Field("swing_grid_symbols", "signals", "Grid sleeve symbols",
          "Comma-separated symbols for the low-ADX grid sleeve.", kind="str"),
    Field("swing_grid_adx_max", "signals", "Grid max ADX",
          "Grid opens only below this daily ADX and exits on breakout above 22.",
          kind="float", lo=10.0, hi=25.0),
    Field("swing_grid_band_pct", "signals", "Grid range band (%)",
          "Half-width of the grid around center price (0.03 = +-3%).",
          kind="float", lo=0.01, hi=0.10),
    Field("swing_grid_outer_stop_pct", "signals", "Grid outer hard stop (%)",
          "Hard stop beyond grid bounds to prevent runaway trend losses.",
          kind="float", lo=0.005, hi=0.05),
    Field("swing_grid_alloc_inr", "signals", "Grid lot size (INR)",
          "Notional INR allocated per grid level.", kind="float", lo=50.0, hi=2000.0),
    Field("tv_webhook_enabled", "signals", "TradingView Webhook Receiver",
          "Accept authenticated TradingView alerts at POST /api/webhook/tv."),
    Field("tv_webhook_secret", "keys", "TradingView Webhook Secret",
          "Shared secret checked on POST /api/webhook/tv.", kind="secret"),
    Field("pyramid_winners_enabled", "exits", "Pyramid Winners (No Martingale)",
          "Allow a single scale-in when an open winner is >= +1R and SL is already at breakeven+."),
    Field("pyramid_add_r", "exits", "Pyramid add-on risk fraction",
          "Risk multiplier for the winner scale-in (e.g. 0.5 = half size).",
          kind="float", lo=0.25, hi=1.0),
    Field("event_blackout_enabled", "protect", "Watch news and economic events",
          "Off: events are ignored entirely."),
    Field("event_bias_mode", "protect", "Trade through news with the AI's bias",
          "On: during an event, Groq reads the public mood (bull / bear); trades with it go "
          "ahead, only trades against a confident bias are skipped. Off: pause all new trades."),
    Field("calendar_caution_enabled", "protect", "Soften confidence around institutional flow",
          "Month-end/quarter-end rebalancing, options and futures expiry, thin weekend "
          "liquidity — a small confidence penalty, never a pause. Separate from the FOMC/"
          "CPI/NFP pause above."),
    Field("event_precedent_enabled", "protect", "Precedent-based event context",
          "Off by default. When on, an upcoming calendar event gets real historical "
          "precedent (same category, same US administration) looked up, measured against "
          "our own price history, and used only to soften confidence a little (same scale "
          "as the row above) or extend a hold-time ceiling. Never a prediction, never lowers "
          "the entry bar."),
    Field("event_precedent_lookahead_days", "protect", "Precedent research: lookahead (days)",
          "How far ahead an event has to be before it gets researched.",
          kind="int", lo=1, hi=30),
    Field("event_precedent_min_sample_size", "protect", "Precedent: min sample size",
          "A brief only counts once at least this many real historical occurrences had "
          "measured market data behind them.", kind="int", lo=1, hi=10),
    Field("event_precedent_extended_hold_enabled", "protect", "Precedent: extended hold",
          "When a usable precedent brief is active and a signal already clears the normal "
          "confidence bar, allow a longer paper-trade hold ceiling than usual. Stop-loss and "
          "sizing are never touched. Has no effect unless the row above is also on."),
    Field("event_precedent_extended_hold_minutes", "protect",
          "Precedent: extended hold ceiling (minutes)",
          "4320 = 3 days.", kind="int", lo=60, hi=20160),
    # Protections
    Field("protections_enabled", "protect", "Protections",
          "Master switch for everything in this group."),
    Field("session_filter_enabled", "protect", "Trade only in session",
          "Only in the hours below (12:30-22:30 IST by default)."),
    Field("session_start_utc", "protect", "Session start",
          "Entered as a UTC hour (Binance's clock); the IST time is shown beside it.",
          kind="int", lo=0, hi=23),
    Field("session_end_utc", "protect", "Session end",
          "Entered as a UTC hour; the IST time is shown beside it.", kind="int", lo=1, hi=24),
    Field("session_weekdays_only", "protect", "Weekdays only", ""),
    Field("daily_loss_limit_pct", "protect", "Daily loss limit (%)",
          "Stop opening trades for the day after this loss.", kind="float", lo=0.5, hi=20),
    Field("max_same_direction_positions", "protect", "Max same-direction positions",
          "All coins move with BTC; this caps correlated exposure.", kind="int", lo=1, hi=10),
    Field("consecutive_loss_cooldown_minutes", "protect", "Adaptive Loss Cooldown (minutes)",
          "Pause coin for at least 1h-1.5h after 2 consecutive stop-outs, extending up to 2h-3h if news sentiment is negative.",
          kind="int", lo=45, hi=240),
    # AI
    Field("groq_signal_review_enabled", "ai", "AI review before a trade",
          "The AI can veto a trade, never add to it."),
    Field("position_review_enabled", "ai", "AI review of open trades",
          "Two close votes 10 minutes apart are needed."),
    Field("groq_postmortem_enabled", "ai", "AI post-mortem after a trade", ""),
    Field("pre_trade_review_cache_ttl_seconds", "ai", "Pre-trade review cache (seconds)",
          "Reuse the last review for a near-identical repeat signal (same symbol/direction/"
          "setup, price within 0.15%). 0 disables.", kind="int", lo=0, hi=900),
    Field("event_monitor_enabled", "ai", "World event monitor",
          "Web-searched news, graded 1 to 5.", live=False),
    Field("move_attribution_enabled", "ai", "Why-it-moved analysis", "Hourly, on /moves."),
    # v2
    Field("v2_shadow_enabled", "v2", "v2 live shadow",
          "Record v2 setups live without trading. Results on /v2."),
    Field("v2_backtest_enabled", "v2", "Daily v2 backtest",
          "07:47 IST every day, in a separate process."),
    Field("v2_backtest_years", "v2", "Backtest years", "", kind="float", lo=0.5, hi=5),
    # Storage
    Field("db_retention_days", "storage", "Days kept in the database",
          "Older rows move to JSON files, never deleted.", kind="int", lo=90, hi=3650),
    # API keys — editable from the phone, no server access needed. Leaving
    # the box blank and saving keeps whatever key is already set; the real
    # value is never sent back to the page once saved, only whether one exists.
    Field("groq_api_key", "keys", "Groq API key",
          "The main AI provider — free tier. console.groq.com/keys",
          kind="secret"),
    Field("openrouter_api_key", "keys", "OpenRouter API key",
          "Falls back to this when Groq is rate-limited or down. openrouter.ai/keys",
          kind="secret"),
    Field("gemini_api_key", "keys", "Google Gemini API key",
          "Quick position reviews and news scoring. aistudio.google.com/apikey",
          kind="secret"),
    Field("anthropic_api_key", "keys", "Anthropic API key",
          "Deepest research and post-mortems (Claude). console.anthropic.com",
          kind="secret"),
    Field("telegram_bot_token", "keys", "Telegram bot token",
          "Deploy, crash and trade alerts. Get one from @BotFather.", kind="secret"),
    Field("telegram_chat_id", "keys", "Telegram chat ID",
          "Where alerts go (your chat with the bot). Not secret.", kind="str"),
    Field("telegram_channel_id", "keys", "Telegram channel for live trades",
          "Friends' channel: every live trade's coin, direction, setup and how it ended - no prices or amounts. "
          "Add the bot as a channel admin, then '@channelname' (public) or the -100... id (private). Empty = off.",
          kind="str"),
    Field("twelvedata_api_key", "keys", "Twelve Data API key",
          "Gold, silver, oil prices. Ignored when Binance only is on. twelvedata.com",
          kind="secret", depends_on={"binance_only_mode": False}),
    Field("coingecko_api_key", "keys", "CoinGecko API key",
          "Optional — raises the free rate limit. Ignored when Binance only is on.",
          kind="secret", depends_on={"binance_only_mode": False}),
    Field("cryptopanic_auth_token", "keys", "CryptoPanic token",
          "News headlines for sentiment. cryptopanic.com/developers/api",
          kind="secret"),
    Field("hf_base_url", "keys", "Hugging Face Space URL",
          "Dedicated web-search and market-analysis Space (e.g. https://user-analyst.hf.space)",
          kind="str"),
    Field("hf_api_token", "keys", "Hugging Face token",
          "One token for everything Hugging Face: create it at huggingface.co/settings/tokens with WRITE access to "
          "your Space (it calls the private Space and updates its files).", kind="secret"),
    Field("hf_space_repo", "keys", "Hugging Face Space name",
          "Your Space as user/name, e.g. dhruvdp/dhruv-llm. 'Update Space' on /keys uploads the app there.",
          kind="str"),
    Field("hf_space_api_key", "keys", "Hugging Face Space key (optional)",
          "Only if your Space sets its own SPACE_API_KEY secret; otherwise the HF token above is used.",
          kind="secret"),
    Field("kaggle_username", "keys", "Kaggle username",
          "For fine-tuning our own model on Kaggle's free GPU (scripts/kaggle_finetune.py).", kind="str"),
    Field("kaggle_key", "keys", "Kaggle API key",
          "kaggle.com -> Settings -> API -> Create New Token (the 'key' value from kaggle.json).", kind="secret"),
    Field("ollama_base_url", "keys", "Local model URL (Ollama)",
          "A model on your own machine, e.g. http://dhruv-ai:11434. Empty = not used.", kind="str"),
    Field("binance_api_key", "keys", "Binance API key (live)",
          "Futures only, withdrawals OFF, IP-restricted to the server. Not used until live trading is wired.",
          kind="secret"),
    Field("binance_api_secret", "keys", "Binance API secret (live)", "Pairs with the key above.", kind="secret"),
    Field("binance_testnet_api_key", "keys", "Binance testnet key", "testnet.binancefuture.com, fake money.",
          kind="secret"),
    Field("binance_testnet_api_secret", "keys", "Binance testnet secret", "Pairs with the testnet key.",
          kind="secret"),
    Field("delta_india_api_key", "keys", "Delta India API key",
          "INR-settled futures on delta.exchange. Create under API Keys; whitelist server IP. "
          "Start with Read only; enable Trading only when ready for live orders.",
          kind="secret"),
    Field("delta_india_api_secret", "keys", "Delta India API secret",
          "Shown once at creation. Pairs with the Delta India key above.", kind="secret"),
    Field("delta_india_testnet_api_key", "keys", "Delta India TESTNET key",
          "Free fake-money account at testnet (cdn-ind.testnet.deltaex.org). Used by the testnet flow check.",
          kind="secret"),
    Field("delta_india_testnet_api_secret", "keys", "Delta India TESTNET secret",
          "Pairs with the testnet key above.", kind="secret"),
    # Delta India behaviour (editable on /settings)
    Field("delta_india_mode", "delta", "Delta India mode",
          "off = ignore. shadow = when a paper swing opens, log the Delta order we WOULD place "
          "(no real order; works with a Read key). testnet = mirror onto the DEMO account with the testnet key "
          "(fake money, real order flow). live = place real orders — also needs "
          "'Allow live orders' below AND a Trading key.",
          kind="choice", choices=("off", "shadow", "testnet", "live")),
    # Which books open paper trades, and the strict intraday rules (owner, 14 Oct 2026)
    Field("paper_open_families", "signals", "Books that open paper trades",
          "swing = the tested 4h/8h swing book only. swing,intraday = also strong intraday signals (rules below).",
          kind="choice", choices=("swing", "swing,intraday")),
    Field("intraday_min_confidence", "signals", "Intraday: minimum confidence",
          "Only intraday signals at or above this confidence open a paper trade.", kind="float", lo=0.6, hi=0.99),
    Field("intraday_min_timeframe_minutes", "signals", "Intraday: minimum signal timeframe (minutes)",
          "60 = 1 hour minimum, no 15-minute trades.", kind="int", lo=15, hi=1440),
    Field("intraday_max_open", "signals", "Intraday: most open at once",
          "Intraday has its own slots; swing trades do not use them.", kind="int", lo=0, hi=10),
    Field("intraday_margin_cap_frac", "signals", "Intraday: max margin per trade (share of equity)",
          "Caps each intraday trade's margin so intraday can never crowd out the swing book.",
          kind="float", lo=0.0, hi=0.5),
    Field("delta_live_coins", "delta", "Coins allowed on live (real money)",
          "Comma list. A swing trade on any other coin goes to paper and the demo only. Add a coin here once it has "
          "proved itself in paper.", kind="str"),
    Field("swing_extra_symbols", "signals", "Extra swing coins (paper + demo)",
          "Comma list traded by the swing book beyond the original 12, e.g. XAUTUSDT (gold), TIAUSDT. Live needs "
          "the coin in 'Coins allowed on live' too.", kind="str"),
    Field("paper_mirrors_live", "signals", "Paper uses the live rules",
          "ON = paper swing trades use the live Delta book's risk %, max open (over live coins; a paper-only coin never "
          "takes a live slot), daily loss limit, leverage rule, whole Delta contracts and Delta's rupee rate - and none of the "
          "extra paper blocks (losing-streak pause, side-risk cap, strategy pause, floor). Live only copies trades paper "
          "opens, so a paper-only block also stopped live.", kind="bool"),
    Field("swing_regime_filter", "signals", "Regime filter (wild-market gate)",
          "dynamic = 3-of-5 consensus (BTC trend, ADX, flow, F&G/funding, news) in wild markets. on = hard gate. shadow = tag only. off = ignore.",
          kind="choice", choices=("dynamic", "on", "shadow", "off")),
    Field("swing_regime_vol_rank_max", "signals", "Regime: max BTC vol rank",
          "Skip (when filter is on) if BTC 30-day vol percentile vs prior year is above this. "
          "Default 0.67. Temporary test: 0.80 through end of Dec 2026, then revert.",
          kind="float", lo=0.50, hi=0.99),
    Field("swing_regime_allow_with_trend", "signals", "Regime: allow with-trend in wild market",
          "ON = when BTC volatility is high, still take signals aligned with BTC's daily EMA50 trend (e.g. shorts in a crash) while blocking counter-trend trades.",
          kind="bool"),
    Field("watchdog_telegram_enabled", "signals", "Watchdog: Telegram stuck alerts",
          "ON = message Telegram at regular intervals whenever the engine is stuck or idle with no trades.",
          kind="bool"),
    Field("watchdog_alert_interval_minutes", "signals", "Watchdog: alert interval (minutes)",
          "How often to re-send a Telegram alert while the engine remains stuck or idle.",
          kind="int", lo=15, hi=1440),
    Field("watchdog_no_trade_hours", "signals", "Watchdog: no-trade threshold (hours)",
          "Alert when 0 positions are open and no trade has opened for this many hours.",
          kind="float", lo=2.0, hi=168.0),
    Field("swing_weak_specs", "signals", "Half-risk swing specs",
          "Comma list like 4h@ichimoku,8h@ichimoku. Those specs trade at swing_weak_spec_factor until trusted. "
          "Empty = all live specs use full risk.",
          kind="str"),
    Field("swing_weak_spec_factor", "signals", "Weak-spec risk factor",
          "Multiply risk by this for specs listed in swing_weak_specs (unless status=trusted).",
          kind="float", lo=0.25, hi=1.0),
    Field("swing_promote_min_trades", "signals", "Promote after N forward trades",
          "Incubating → trusted once a spec has this many forward trades and mean R clears the t-line.",
          kind="int", lo=5, hi=100),
    Field("swing_candidate_strategies", "signals", "Paper-only candidate strategies",
          "Scanned like swing specs but never open the paper wallet / Delta. Feed the candidates book.",
          kind="str"),
    Field("delta_testnet_mirror", "delta", "Also copy trades to the demo account",
          "ON = every paper swing trade is also placed on the Delta demo (fake money) while live runs, for testing. "
          "The kill switch does not stop the demo.", kind="bool"),
    Field("delta_india_kill_switch", "delta", "Delta KILL SWITCH",
          "ON = no new Delta orders at all. Open positions keep their exchange stops.", kind="bool"),
    Field("delta_india_daily_loss_pct", "delta", "Delta daily loss limit (share of wallet)",
          "No new Delta orders for the rest of the UTC day once the wallet is this far below the day's start. "
          "0.10 = Rs50 on Rs500.", kind="float", lo=0.0, hi=0.5),
    Field("delta_india_min_leverage", "delta", "Delta minimum leverage",
          "Leverage is set on Delta before each trade (highest that keeps liquidation 2x beyond the stop, max 10x); "
          "never below this. The paper book uses the same rule. Profit/loss per trade comes from the risk %, not "
          "leverage.", kind="int", lo=1, hi=10),
    Field("delta_india_round_up_risk_pct", "delta", "Round up to 1 contract (max risk)",
          "When the risk % buys less than one Delta contract, take one contract if it risks at most this share of the "
          "wallet. 0.05 = up to Rs25 on Rs500. 0 = never round up. Paper uses the same rule.", kind="float", lo=0.0,
          hi=0.10),
    Field("delta_india_min_wallet_inr", "delta", "Delta wallet floor (Rs)",
          "No new Delta orders at all once the wallet is below this. 0 = off.", kind="float", lo=0.0, hi=1e7),
    Field("delta_india_floor_frac", "delta", "Floor as a share of money deposited",
          "The floor follows deposits and withdrawals on Delta (not wins or losses): 0.5 = no new orders once the "
          "wallet is below half of what you put in. 0 = use the fixed floor above.", kind="float", lo=0.0, hi=0.9),
    Field("delta_india_capital_base_inr", "delta", "Money put in before the deposit history (Rs)",
          "Opening capital Delta's transaction history does not show. Added to the deposits counted from the date below.",
          kind="float", lo=0.0, hi=10_000_000.0),
    Field("delta_india_capital_since", "delta", "Count deposits from (YYYY-MM-DD)",
          "Deposits and withdrawals before this date are inside the opening capital above and are not counted again.",
          kind="str"),
    Field("delta_india_rules_from_inr", "delta", "Kill + profit rules enforce from (Rs put in)",
          "Below this much money put in, the kill rule and the profit-withdrawal rule only report what they would do. "
          "0 turns both off.", kind="float", lo=0.0, hi=100_000_000.0),
    Field("delta_india_kill_after_trades", "delta", "Kill rule: judge after this many live trades",
          "After this many live trades, if the book's profit (wallet minus money put in) is below zero, new live "
          "entries stop until you acknowledge.", kind="int", lo=20, hi=1000),
    Field("delta_india_withdraw_share", "delta", "Profit rule: share of last month's profit to withdraw",
          "Asked on the 1st of each month; not traded with until withdrawn (when enforcing).",
          kind="float", lo=0.0, hi=1.0),
    Field("delta_india_kill_rule_ack", "delta", "Kill rule acknowledgement",
          "Paste the trip id from the kill-rule alert (e.g. KILL-20270115-0905) after reviewing, to allow live entries "
          "again.", kind="str"),
    Field("delta_india_live_orders", "delta", "Allow live Delta orders (second gate)",
          "Even when mode is live, orders are blocked until this is ON. Keep OFF until you "
          "explicitly want real INR futures fills.", kind="bool"),
    Field("delta_india_risk_pct", "delta", "Delta risk per trade (of INR wallet)",
          "Fraction of available INR balance risked to the stop on each mirrored trade.",
          kind="float", lo=0.002, hi=0.03),
    Field("delta_india_max_open", "delta", "Delta max open positions",
          "Cap on mirrored Delta positions. 0 = no limit.", kind="int", lo=0, hi=20),
    Field("delta_india_base_url", "delta", "Delta India API base URL",
          "Production: https://api.india.delta.exchange — not api.delta.exchange (Global).",
          kind="str"),
    # World news engine (Cursor PR #45, merged 31 Oct 2026): labels and pages only, never trades. Owner 31 Oct: "how to
    # access this page" - its switches were only in code, so nothing could turn it on.
    Field("news_engine_enabled", "news", "World news engine (master switch)",
          "ON = the parts switched on below collect every 5 minutes. Labels and pages only: never opens or sizes a "
          "trade.", kind="bool"),
    Field("news_portal_widgets_enabled", "news", "Show World / Events / Calendar pages",
          "Command > World, Events and Calendar read the news engine's tables.", kind="bool"),
    Field("news_event_resolver_enabled", "news", "Build world events from headlines",
          "Turns collected headlines and calendar prints into events (closed after 6 h to 7 days).", kind="bool"),
    Field("news_collector_central_bank_rss_enabled", "news", "Central bank press (Fed, ECB)",
          "Official RSS feeds. No key needed.", kind="bool"),
    Field("news_collector_regional_rss_enabled", "news", "World headlines (BBC World)",
          "RSS. No key needed.", kind="bool"),
    Field("news_collector_polymarket_odds_enabled", "news", "Polymarket odds", "Public API. No key needed.",
          kind="bool"),
    Field("news_collector_kalshi_odds_enabled", "news", "Kalshi odds", "Public API. No key needed.", kind="bool"),
    Field("news_collector_defillama_enabled", "news", "DeFi totals (DefiLlama)",
          "Top 25 chains once an hour. No key needed.", kind="bool"),
    Field("news_collector_cross_asset_prices_enabled", "news", "Cross-asset prices", "CoinGecko. No key needed.",
          kind="bool"),
    Field("news_collector_binance_liquidations_enabled", "news", "Binance liquidations",
          "A 3-second sample of the public liquidation stream each run. No key needed.", kind="bool"),
    Field("news_collector_gdelt_15m_enabled", "news", "GDELT 15-minute file",
          "Records the latest GDELT export (articles are not parsed on the server yet).", kind="bool"),
    Field("news_collector_economic_calendar_enabled", "news", "Economic calendar (FMP)",
          "Needs the FMP API key on /keys.", kind="bool"),
    Field("news_collector_us_treasury_fred_enabled", "news", "US Treasury data (FRED)",
          "Needs the FRED API key on /keys.", kind="bool"),
    Field("fmp_api_key", "keys", "Financial Modeling Prep API key", "For the economic calendar.", kind="secret"),
    Field("fred_api_key", "keys", "FRED API key", "For US Treasury / fiscal data.", kind="secret"),
)
BY_KEY = {f.key: f for f in FIELDS}

# Old strategy_config columns that map onto fields, for the one-time seed.
LEGACY_STRATEGY = ("crypto_min_confidence", "high_conviction_only",
                   "crypto_volume_spike_enabled", "crypto_htf_filter_enabled",
                   "binance_klines_enabled", "binance_oi_enabled", "orderflow_enabled",
                   "groq_signal_review_enabled")


def coerce(field: Field, value):
    """The value in the field's type and range, or ValueError."""
    if field.kind == "bool":
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if field.kind in ("int", "float"):
        num = float(value)
        if num != num:
            raise ValueError(f"{field.key}: not a number")
        if field.lo is not None and num < field.lo:
            raise ValueError(f"{field.key}: below {field.lo}")
        if field.hi is not None and num > field.hi:
            raise ValueError(f"{field.key}: above {field.hi}")
        return int(round(num)) if field.kind == "int" else num
    if field.kind == "choice":
        if value not in field.choices:
            raise ValueError(f"{field.key}: not one of {field.choices}")
        return value
    if field.kind in ("str", "string"):
        return "" if value is None else str(value).strip()
    if field.kind == "secret":
        # "" means "leave it as it is" — a key is never cleared by accident
        # from a blank box, and the caller filters "" out before saving so a
        # blank submission never overwrites a real key with nothing.
        return "" if value is None else str(value).strip()
    return value


def apply(settings, values: dict) -> list[str]:
    """Set known keys on the live settings object. Returns the keys applied."""
    done = []
    for key, value in values.items():
        field = BY_KEY.get(key)
        if field is None:
            continue
        if field.kind == "secret":
            from config.secret_box import open_
            value = open_(value)                      # stored encrypted ({"enc": ...}) or, older rows, plain
            if not value:
                continue
        try:
            coerced = coerce(field, value)
            if field.kind == "secret" and _is_secret_str(settings, key):
                from pydantic import SecretStr
                coerced = SecretStr(coerced)
            setattr(settings, key, coerced)
            done.append(key)
        except (TypeError, ValueError):
            continue
    return done


def _is_secret_str(settings, key: str) -> bool:
    """True if the Settings field is a SecretStr (every key added later, not only SECRET_STR_KEYS)."""
    if key in SECRET_STR_KEYS:
        return True
    f = type(settings).model_fields.get(key) if hasattr(type(settings), "model_fields") else None
    return f is not None and "SecretStr" in str(f.annotation)


def seal_secrets(values: dict) -> dict:
    """Encrypt every secret in a dict about to be saved (no-op without SECRETS_MASTER_KEY)."""
    from config.secret_box import seal
    return {k: (seal(v) if BY_KEY.get(k) is not None and BY_KEY[k].kind == "secret" and isinstance(v, str) else v)
            for k, v in values.items()}


def _is_set(settings, key: str) -> bool:
    v = getattr(settings, key, None)
    if v is None:
        return False
    return bool(v.get_secret_value()) if hasattr(v, "get_secret_value") else bool(v)


# What /settings shows (owner, 18 Oct 2026: "too many options, most of them are of no use and confusing").
# main: a few plain sections, in this order. advanced: one collapsed section. Everything else (not a key) is
# retired: hidden on the page, but its saved value is still applied - hiding never changes how the engine runs.
MAIN_SECTIONS: dict[str, tuple[str, ...]] = {
    "Live ₹ · Delta India": ("delta_india_kill_switch", "delta_india_mode", "delta_india_live_orders",
                             "delta_india_risk_pct", "delta_india_max_open", "delta_india_daily_loss_pct",
                             "delta_india_min_wallet_inr", "delta_india_min_leverage", "delta_india_round_up_risk_pct",
                             "delta_live_coins",
                             "delta_testnet_mirror"),
    "Paper book": ("paper_mirrors_live", "paper_open_families", "swing_extra_symbols",
                   "swing_regime_filter", "swing_regime_vol_rank_max", "swing_regime_allow_with_trend",
                   "swing_weak_specs", "swing_weak_spec_factor", "swing_promote_min_trades",
                   "swing_candidate_strategies"),
    "News & AI": ("event_blackout_enabled", "news_sentiment_enabled", "event_monitor_enabled",
                  "move_attribution_enabled", "groq_postmortem_enabled"),
}
ADVANCED = frozenset({
    # world news engine (31 Oct 2026; collapsed so the page stays short)
    "news_engine_enabled", "news_portal_widgets_enabled", "news_event_resolver_enabled",
    "news_collector_central_bank_rss_enabled", "news_collector_regional_rss_enabled",
    "news_collector_polymarket_odds_enabled", "news_collector_kalshi_odds_enabled",
    "news_collector_defillama_enabled", "news_collector_cross_asset_prices_enabled",
    "news_collector_binance_liquidations_enabled", "news_collector_gdelt_15m_enabled",
    "news_collector_economic_calendar_enabled", "news_collector_us_treasury_fred_enabled",
    "delta_india_floor_frac", "delta_india_capital_base_inr", "delta_india_capital_since", "delta_india_rules_from_inr", "delta_india_kill_after_trades", "delta_india_withdraw_share", "delta_india_kill_rule_ack", "delta_india_base_url", "delta_only_mode", "delta_india_data_enabled", "delta_klines_seconds",
    "binance_only_mode", "binance_klines_enabled", "binance_klines_seconds", "binance_ws_enabled",
    "binance_oi_enabled", "coindcx_enabled", "coingecko_enabled", "twelvedata_enabled", "db_retention_days",
    "intraday_min_confidence", "intraday_min_timeframe_minutes", "intraday_max_open", "intraday_margin_cap_frac",
    "watchdog_telegram_enabled", "watchdog_alert_interval_minutes", "watchdog_no_trade_hours",
})
_MAIN_SECTION = {k: sec for sec, keys in MAIN_SECTIONS.items() for k in keys}
_RANK = {k: i for keys in MAIN_SECTIONS.values() for i, k in enumerate(keys)}


def tier_of(key: str, group: str) -> str:
    """'main' | 'advanced' | 'retired' | 'key' (API keys live on /keys)."""
    if group == "keys":
        return "key"
    if key in _MAIN_SECTION:
        return "main"
    return "advanced" if key in ADVANCED else "retired"


def describe(settings, stored: dict) -> list[dict]:
    """
    Every field with its current value and where that value comes from.

    A field of kind="secret" never carries its real value here — this feeds
    a public, unauthenticated GET — only whether one is set.
    """
    return [{
        "key": f.key, "group": f.group, "group_label": GROUPS[f.group],
        "label": f.label, "help": f.help, "kind": f.kind, "live": f.live,
        "lo": f.lo, "hi": f.hi,
        "choices": list(f.choices) if f.choices else None,
        "value": None if f.kind == "secret" else getattr(settings, f.key, None),
        "is_set": _is_set(settings, f.key) if f.kind == "secret" else None,
        "source": "saved" if f.key in stored else "default",
        "depends_on": f.depends_on,
        "tier": tier_of(f.key, f.group), "section": _MAIN_SECTION.get(f.key, ""), "rank": _RANK.get(f.key, 99),
    } for f in FIELDS]
