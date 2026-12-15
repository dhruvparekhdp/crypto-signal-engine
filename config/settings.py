from __future__ import annotations

import os

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


def _settings_env_file() -> str | None:
    """`.env` in production. Pytest sets CRYPTO_ENGINE_ENV_FILE empty so a
    developer file (exchange keys, live switches) is not loaded."""
    if "CRYPTO_ENGINE_ENV_FILE" not in os.environ:
        return ".env"
    return os.environ.get("CRYPTO_ENGINE_ENV_FILE") or None


class Settings(BaseSettings):
    """
    Application environment configuration.
    Non-secret parameters and toggles are managed dynamically in the database
    via the /settings admin UI.
    """
    model_config = SettingsConfigDict(
        env_file=_settings_env_file(), env_file_encoding="utf-8", extra="ignore")

    # Core Server & Storage
    database_url: str = "sqlite+aiosqlite:///./crypto_engine.db"
    # Path to the CA certificate the database server's certificate is signed
    # by. Aiven issues each project its own CA rather than using a public one,
    # so `sslmode=verify-full` cannot work without pointing at that file —
    # which is why the URL has always said `require`, i.e. encrypt but do not
    # check who is on the other end. Download the project CA from the Aiven
    # console, put it on the box, set this, and change the URL to verify-full.
    database_ssl_ca: str = ""

    # How long each kind of row is kept.
    #
    # These were one hardcoded `days=3` covering snapshots, commodity snapshots
    # and the signal log alike. Three days is right for a log you read when
    # something breaks. It is fatal for a training set: crypto_snapshots is the
    # only table with features AND forward-looking labels, and a cleanup job
    # every six hours meant no model could ever be fitted on more than three
    # days of it. Nothing about the plan to learn from history works until
    # history survives.
    #
    # The cost of keeping it is small. Seven symbols at one snapshot every two
    # minutes is ~5,000 rows a day; at roughly 150 bytes a row, 120 days is
    # about 90 MB — well inside a free managed-Postgres tier.
    # How long a snapshot stays in the LIVE table. Older rows are moved to
    # crypto_snapshots_archive / commodity_snapshots_archive, never deleted:
    # all history is kept for later analysis. 0 = never move.
    # The signal log is never trimmed at all — it is the evaluation record.
    snapshot_retention_days: int = 120
    port: int = 8080

    # Telegram Notifications (optional in dev, required in prod)
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: str | None = None
    # a Telegram channel that gets every LIVE trade, without prices or amounts (notifications/channel_feed.py;
    # owner 23 Oct 2026). '@name' for a public channel, '-100...' for a private one. Empty = off
    telegram_channel_id: str | None = None

    # Groq AI Sentinel (Key in env; Model chosen via Admin UI in DB)
    groq_api_key: SecretStr | None = None
    groq_model: str = "qwen/qwen3.8-27b"
    groq_signal_review_enabled: bool = True

    # What a REJECT verdict costs the signal's confidence. Sized to sink a
    # typical 0.70-0.75 setup below the threshold while leaving a strong one
    # standing: the reviewer gets a real say without a unilateral veto, and
    # the confidence threshold stays the single place a signal is refused.
    groq_reject_penalty: float = 0.15
    # A CAUTION verdict used to cost nothing unless the model's own
    # confidence_delta happened to be negative — a diplomatic "proceed with
    # caution" could pass through at delta 0.0. This guarantees a minimum
    # cost: applied as delta = min(delta, -groq_caution_min_penalty), so it
    # only ever makes the penalty MORE negative, never overrides a larger
    # self-assessed one. Deliberately smaller than groq_reject_penalty —
    # CAUTION is not REJECT.
    groq_caution_min_penalty: float = 0.01

    # A second signal on the same symbol/direction/setup, fired minutes
    # apart with the price barely moved, is not a new question — it is the
    # same question asked twice. Cache the last real pre-trade review
    # answer and reuse it while BOTH hold: within this many seconds, and
    # within a small relative move of the price that was actually reviewed
    # (collectors/macro_sentinel.py's _PreTradeReviewCache). Short on
    # purpose — this is a safety-relevant AI review, not a read-heavy
    # endpoint, so the window stays tight even though it is configurable.
    # 0 disables the cache outright.
    pre_trade_review_cache_ttl_seconds: int = 180

    # Two jobs, two models. The pre-trade check holds a signal up while it
    # runs, so it buys speed. The post-mortem runs after the money is already
    # decided and nothing waits on it, so it buys judgement instead.
    groq_postmortem_model: str = "openai/gpt-oss-120b"
    groq_postmortem_enabled: bool = True

    # Only the gpt-oss models take this. Anything else 400s on it, so the
    # client retries once without it rather than treating an unsupported
    # parameter as an unsupported model and silently downgrading.
    groq_reasoning_effort: str = "high"

    # ── Model providers ──────────────────────────────────────────────────
    #
    # Four accounts, three jobs, and the jobs want different things.
    #
    # A pre-trade check sits in the signal path: if it has not answered in a
    # couple of seconds the price it was asked about is gone, so it wants the
    # fastest model that follows instructions. Groq at ~1000 tok/s is that,
    # and OpenRouter behind it turns a free-tier rate limit — which arrives at
    # the worst moment, by definition — into a slower answer rather than a
    # silently missing one.
    #
    # A post-mortem on a closed trade has no deadline whatsoever. The trade is
    # booked; nothing waits on it. What it produces is a labelled dataset that
    # only becomes worth having if the labels are any good, so it gets real
    # reasoning. At roughly 600 reviews a month this is a couple of dollars.
    #
    # The weekly research pass reads aggregated statistics — a few kilobytes,
    # never raw candles — and proposes what to test next. Four calls a month,
    # so it gets the strongest model available and the cost is a rounding
    # error.
    #
    # Format: "provider:model, provider:model" in preference order. Unknown
    # providers and entries whose key is unset are skipped, so a chain can
    # name a provider you have not signed up for yet without breaking.
    openrouter_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None

    # Free models only on OpenRouter (the account has no credits: paid models and the :online search
    # plugin return HTTP 402). Chains that must search therefore end on Groq's own +search tool.
    # Groq first, as the owner asked, and every chain that does not need web search ends on OpenRouter: a
    # Groq free-tier 429 is org-wide, so consecutive Groq entries all die
    # together and only a different provider at the tail survives it.
    # qwen/qwen3.8-27b is deliberately not a Groq lead (live 1 Oct logs: 400
    # JSON-validation failures and 429 "request too large" on every call).
    # Web search is gpt-oss with Groq's
    # built-in browser_search tool ("+search"): groq/compound and
    # compound-mini were decommissioned on 21 Sep 2026 and now return errors.
    # The reviews it writes are stored with their news context so the local
    # model can study them later.
    # 15 Oct 2026 bake-off (data/lab/ai_bakeoff.json, docs/AI_REVAMP_PLAN.md): Groq answered 100% in valid JSON in
    # 1-4 s and was honest on an unreleased-data trap; OpenRouter's free models were rate-limited (429), blocked (403)
    # or returned broken JSON; HF Llama-3.1-8B timed out at 4 min; the Space's 3B analyst takes 430 s. Chains are
    # Groq-first (fast, honest), never three Groq entries in a row (one shared rate limit), and a non-Groq last resort
    # (OpenRouter Nemotron answered single small questions honestly; it fails on 30-item batches). Claude gets its own
    # roles in phase B (owner brief, trade notes, weekly audit) instead of leading these.
    llm_chain_pre_trade: str = (
        "groq:openai/gpt-oss-120b, gemini:gemini-3.5-flash-lite, groq:openai/gpt-oss-20b, "
        "openrouter:nvidia/nemotron-3-ultra-550b-a55b:free")
    llm_chain_post_trade: str = (
        "groq:openai/gpt-oss-120b, gemini:gemini-3.5-flash-lite, groq:openai/gpt-oss-20b, "
        "gemini:gemini-3.1-flash-lite, openrouter:nvidia/nemotron-3-ultra-550b-a55b:free")
    # The world-events briefing. Every entry can actually search.
    # 18 Oct 2026: Gemini Flash-Lite first (500 free calls/day each) with our own headlines injected; Groq's browser
    # search (10-36k tokens a call, spent the free daily quota) only as the fallback
    llm_chain_briefing: str = (
        "gemini:gemini-3.5-flash-lite+search, gemini:gemini-3.1-flash-lite+search, "
        "groq:openai/gpt-oss-20b+search, openrouter:nvidia/nemotron-3-ultra-550b-a55b:free+search")
    market_briefing_enabled: bool = True
    market_briefing_minutes: int = 180         # 15 Oct: briefing news had no predictive value; it is a risk radar
    # After a briefing that found nothing, wait this long before the next one unless an event is near.
    market_briefing_quiet_minutes: int = 120
    # Hourly: why each watchlist coin moved, and how our signals fared.
    # AI plan step 7 (18 Oct 2026): a short note when a swing trade opens and closes, from facts only
    trade_notes_enabled: bool = True
    llm_chain_trade_note: str = ("gemini:gemini-3.5-flash-lite, gemini:gemini-3.1-flash-lite, groq:openai/gpt-oss-20b, "
                                 "openrouter:nvidia/nemotron-3-ultra-550b-a55b:free")
    llm_chain_attribution: str = (
        "gemini:gemini-3.5-flash-lite+search, gemini:gemini-3.1-flash-lite+search, "
        "groq:openai/gpt-oss-20b+search, openrouter:nvidia/nemotron-3-ultra-550b-a55b:free+search")
    move_attribution_enabled: bool = True
    # The event monitor: adaptive, jittered web checks with a daily cap.
    event_monitor_enabled: bool = True
    event_monitor_daily_cap: int = 40           # 3-tier AI revamp: capped at 40/day (quiet 60m)
    # 27 Oct: 8 a day ran out at 10:08 UTC on the day before an FOMC (7 runs in one level-4 burst) and the monitor was
    # blind for 8 h; Gemini flash-lite had used 22 of its 500 a day. Runs within 2 h of a scheduled release do not count.
    event_monitor_release_cap: int = 12
    event_monitor_max_quiet_minutes: int = 60   # quiet briefing refresh at most every 60m
    llm_chain_briefing_calm: str = (
        "gemini:gemini-3.1-flash-lite+search, gemini:gemini-3.5-flash-lite+search, "
        "groq:openai/gpt-oss-20b+search, openrouter:nvidia/nemotron-3-ultra-550b-a55b:free+search")
    # Labelling past moves from the Binance lake (scripts/review_history.py).
    # Local first: it is bulk work and the free Groq requests are shared with
    # live trading. The biggest moves use web search to find that day's news.
    llm_chain_history: str = (
        "ollama:qwen3:8b, groq:openai/gpt-oss-120b, "
        "openrouter:nvidia/nemotron-3-ultra-550b-a55b:free")
    llm_chain_history_search: str = (
        "groq:openai/gpt-oss-120b+search, groq:openai/gpt-oss-20b+search")
    # Entry protections (analysis/protections.py): session window, daily
    # loss limit, losing-streak brake, pair cooldown, correlated exposure,
    # stop-vs-fee floor and liquidation distance.
    # Profit lock (the owner's exit): once price moves this % in favour, the
    # stop jumps to lock_to % beyond entry (never less than costs), then
    # trails trail % behind the best price. analysis.paper_trading.ProfitLock.
    # Swing book (analysis/swing_book.py): the 4h strategies that survived the 5-year test, traded with
    # exactly the tested exits (3xATR stop, 3R target, 7 days). paper_open_families decides which signal
    # families may open paper trades; the rest are logged as shadow signals only.
    swing_enabled: bool = True
    # Dec 2026 lab screen (live ladder exit, 2021→, 10 coins): breakout_retest n=20 beat pullback and
    # tsmom n=24 (+0.098R, CI 0.04–0.16, null z≈3.6) and is promoted onto the live 4h book.
    swing_strategies: str = ("2h@vol_breakout:z=3.0,2h@donchian:n=100,"
                             "4h@breakout_confirmed:k=2.0;n=55,4h@keltner_break:k=1.5,"
                             "4h@vol_breakout:z=3.0,4h@donchian:n=100,4h@ichimoku,"
                             "4h@breakout_retest:n=20,4h@regime_switch:adx_split=18,"
                             "8h@keltner_break:k=2.0,8h@vol_breakout:z=3.0,8h@donchian:n=100,8h@ichimoku")
    # Paper-only incubator (never Delta / paper wallet until promoted).
    swing_candidate_strategies: str = (
        "2h@keltner_break:k=2.5,4h@trend_pullback,4h@tsmom:n=24"
    )
    swing_scan_seconds: int = 300
    # Several trades on one coin (owner 28 Oct 2026: "switch it on with one rule it stops after 3 days, then we will
    # review"): up to swing_max_per_coin swing trades per coin, all the same direction, each from a different strategy
    # (live_sim, max 4 open: avg R 0.28 -> 0.37 / 0.34 at Rs10k and 0.29 -> 0.34 / 0.39 at Rs800 in 2021-24 / 2025-26,
    # deepest drop 40 -> 31% / 34 -> 29%). Paper and live. After swing_multi_per_coin_until (UTC) it is 1 per coin
    # again by itself; trades already open keep running. Review moved to 2 Nov (owner, 31 Oct), then extended one
    # week to 9 Nov 17:30 IST (owner, 2 Nov: "extend for 1 week more").
    swing_max_per_coin: int = 3
    swing_multi_per_coin_until: str = "2026-11-09T12:00:00"
    swing_risk_pct: float = 0.03
    # Backtest (scripts/portfolio_wallet, fixed vs adaptive): cutting risk in drawdowns barely reduced the
    # worst drawdown but halved the profit, so fixed risk is the default.
    # 7 Oct 2026, owner: risk moves between swing_risk_min and swing_risk_pct. Backtest (scripts/wallet_plan_backtest,
    # variant F): median 12-month x2.08, typical worst fall 23% vs 29% at flat 3%.
    swing_adaptive_risk: bool = True
    swing_risk_min: float = 0.01
    # Specs that trade at a reduced risk share until trusted. Empty (Dec 2026): both Ichimoku
    # specs cleared for full risk after the owner ended the half-risk review hold.
    swing_weak_specs: str = ""
    swing_weak_spec_factor: float = 0.5
    swing_max_open: int = 0                   # 0 = no limit: free margin and leverage decide how many fit
    swing_max_leverage: float = 10.0          # a ceiling: each trade uses the lowest leverage its margin needs
    # One trade's margin is capped at this share of the wallet (0 = no cap). Without it the first trade took
    # nearly all free margin at 1x and the book froze (7 Oct 2026). 0.15 leaves room for ~6 trades.
    swing_max_margin_frac: float = 0.15
    # Size swing trades to Binance USD-M rules (step size, min quantity, min order value: analysis/binance_filters)
    swing_binance_rules: bool = True
    # Strategy registry (analysis/strategy_registry.py): forward clock per spec, only incubating/trusted specs trade,
    # and a spec pauses when its forward drawdown passes factor x its own 5-year backtest worst (0 = alarm off).
    swing_registry: bool = True
    swing_dd_alarm_factor: float = 1.0
    # Roadmap F-3: incubating -> trusted. Dec 2026: 12 trades (was 30) so a busy week can promote
    # without waiting a calendar month; t-line still one-sided ~95% on mean R > 0.
    swing_promote_min_trades: int = 12
    swing_promote_t: float = 1.645
    # Profit lock on open swing trades (owner, 12 Oct 2026): off | be | trail. Chosen by scripts/run_lab lock_* exits.
    # 13 Oct backtest (data/lab/smart_exits_results.json): ladder = same returns as no lock (24m x3.96), smaller falls
    # (21%/31% vs 23%/33%) and trades free their margin ~2 days sooner (median hold 3.5 vs 5.6 days).
    swing_lock_mode: str = "ladder"
    swing_lock_ladder: str = "1:0,1.5:0.5,2:1,2.5:1.5"
    # Robustness grid 13 Oct (data/lab/robust_results.json, rb_std_c60_b25): each lock 0.25R further away, and a
    # stop that has been moved into profit fires only when a 1h candle CLOSES beyond it (the original stop stays
    # instant). 12m x2.62 / 24m x4.50 / worst fall 28% vs the wick-triggered ladder x2.33 / x3.96 / 31%.
    swing_lock_buffer_r: float = 0.25
    swing_lock_confirm_min: int = 60          # 0 = locked stops fire on any touch
    # Trail past 3R (owner 30 Oct 2026, "yes switch to trailing past 3R"): once the best price is swing_trail_after_r R in profit the
    # stop trails swing_trail_r R behind it, on a touch (no 1 h confirmation) and as the exact Delta stop. Lab
    # (trial ledger family exit_spikes, 4,613 trades): +0.210 / +0.249R -> +0.231 / +0.302R; live sim at Rs800 avg R
    # 0.32 / 0.42 -> 0.36 / 0.43, deepest drop 42 / 33% -> 50 / 35%. 0 = the old fixed 3R target.
    swing_trail_after_r: float = 3.0
    swing_trail_r: float = 1.0
    swing_partial_tp_r: float = 2.0            # 0 = off; scale out 50% at 2R on paper swing trades, trail rest
    swing_partial_tp_frac: float = 0.5         # fraction of position closed at partial TP (0.1 - 0.9)
    swing_breakeven_r: float = 0.0             # 0 = off; >0 auto-moves SL to breakeven + fees once R >= threshold
    swing_retest_entry_pct: float = 0.0        # 0 = immediate market entry; >0 queues limit-on-retest (frac of stop dist)
    swing_retest_ttl_minutes: int = 120        # minutes a Limit-on-Retest order stays active before expiring
    swing_grid_enabled: bool = False           # Phase 2: bounded futures grid in low-ADX chop
    swing_grid_symbols: str = "btcusdt,ethusdt,solusdt"
    swing_grid_adx_max: float = 18.0
    swing_grid_band_pct: float = 0.03
    swing_grid_outer_stop_pct: float = 0.015
    swing_grid_alloc_inr: float = 150.0
    tv_webhook_enabled: bool = False           # Phase 2: TradingView webhook receiver (/api/webhook/tv)
    tv_webhook_secret: str = ""
    pyramid_winners_enabled: bool = False      # Phase 3: scale-in +0.5R only on locked-BE winners (no Martingale)
    pyramid_add_r: float = 0.5
    swing_conviction_sizing: bool = True       # scale paper risk 0.75x-1.25x from market_intel + news sentiment
    # The target always rests on Delta (owner 30 Oct 2026: "keep 3r normal swing target only, increase when it reaches
    # 2.5R +"): every trade opens with the normal 3R target; once the best price is swing_target_chase_after_r R in
    # profit, the target stays swing_target_chase_gap_r R beyond the best price and only ever moves further out, so a
    # sudden spike is booked on the exchange while a steady trend keeps running on the trailing stop. 0 = fixed 3R.
    swing_target_chase_after_r: float = 2.5
    swing_target_chase_gap_r: float = 0.5
    swing_lock_after_r: float = 2.0
    swing_lock_trail_atr: float = 3.0
    swing_hold_minutes: int = 10080
    swing_signal_max_age_minutes: int = 60
    # Regime check (analysis/regime_gate.py): skip swing signals when Bitcoin's 30-day volatility is in the top
    # third of its past year, or the coin's daily ADX is above 30. "shadow" tags every signal and still trades it,
    # so the live book can confirm the backtest before the filter is allowed to block anything; "on" skips.
    swing_perp_prices: bool = True              # swing positions priced on perp market
    swing_signal_source: str = "binance"        # 'binance' (deep liquidity + backtest parity) or 'delta'
    swing_max_basis_pct: float = 0.015          # skip non-proxy trade if |delta - binance| / binance > 1.5%
    paper_gap_fills: bool = True                # a live stop that price gapped through fills at the price seen
    swing_config_fail_closed: bool = True
    # Account guards for the swing book (plan L2/L3): a daily loss limit and losing-streak pause sized for 3% risk
    # trades, the same news blackout / news-bias rule as the intraday book, and a cap on total open risk per side.
    swing_account_guards: bool = True
    swing_daily_loss_pct: float = 9.0
    swing_streak_pause_after: int = 3
    swing_streak_pause_minutes: int = 120
    # off (owner, 27 Oct 2026: "news should never go blackout ... why block"): the 5-year swing backtest never had a
    # blackout; swing entries within 24 h after an FOMC / jobs report averaged +1.11R (n 169) vs +0.34R otherwise,
    # and AI-tagged headline windows blocked 7 of 11 swing signals on 24 Oct (e.g. UK inflation filed as a blackout)
    swing_news_guard: bool = False
    # 12 Oct 2026: 9% -> 12%. Backtest (live wallet setup): 12-month median x2.08 -> x2.25, 24-month x3.41 -> x3.85,
    # worst fall 31% -> 32%; 15-20% added nothing. At 9%, three 3% shorts blocked every new signal for 4 days.
    swing_max_side_risk_pct: float = 0.12       # 0 = off
    swing_regime_fail_closed: bool = True       # regime data unavailable -> skip the trade (plan L8)       # a mistake in swing_strategies pauses swing trading (and alerts)
    swing_regime_filter: str = "dynamic"
    swing_regime_vol_rank_max: float = 0.67
    swing_regime_adx_max: float = 0.0          # 0 = trend check off: it blocked 10 of 12 coins in a trending week
    swing_regime_allow_with_trend: bool = True # allow signals aligned with BTC daily EMA50 trend in wild markets
    swing_regime_min_votes: int = 3            # dynamic mode: require N of 5 factors in wild market
    watchdog_telegram_enabled: bool = True
    watchdog_alert_interval_minutes: int = 120 # re-alert on Telegram every N minutes while system is stuck/idle
    watchdog_no_trade_hours: float = 24.0      # flag stuck when 0 open trades and no trade opened within N hours
    # Crypto signals arrive in same-direction clusters (97% of multi-signal bars), so several open trades are one
    # bet. Capping trades per direction did more for the backtested wallet than any risk level.
    swing_max_same_side: int = 0              # 0 = no limit (2 was the best backtest setting; see design notes)
    # Five years show no edge on these: original and mirror both average about zero.
    swing_exclude_symbols: str = "BCHUSDT,LTCUSDT"
    # Coins the swing book trades beyond the original 12 (owner, 18 Oct 2026: gold and TIA, paper + demo first). They
    # must also be on the watchlist so prices are collected. Live trading is gated separately by delta_live_coins.
    swing_extra_symbols: str = (
        "XAUTUSDT,TIAUSDT,PAXGUSDT,ZECUSDT,AAVEUSDT,ENAUSDT,STRKUSDT,UNIUSDT,HYPEUSDT,XMRUSDT,"
        "EDENUSDT,INITUSDT,EVAAUSDT,RIVERUSDT,NMRUSDT,SLVONUSDT,OILUSDT"
    )
    # Owner, 18 Oct 2026: "make paper cycle setup as same as delta live from leverage to all the options... remove other
    # blocking setting keep basic daily loss and one direction... no floor". On: paper swing trades use the live Delta
    # book's risk (delta_india_risk_pct, fixed), max open (delta_india_max_open, counted over live coins; a coin not on
    # the live list is paper-only and does not take a live slot), daily loss limit (delta_india_daily_loss_pct), leverage rule, stop checks,
    # whole Delta contracts and Delta's USD-INR rate. Off: no losing-streak pause, side-risk cap, strategy-registry
    # pause, adaptive or half risk, margin-slot cap or floor. Signal rules stay: BTC-volatility filter, release-window
    # skip, excluded coins, one trade per coin.
    paper_mirrors_live: bool = True
    shadow_signal_alerts: bool = False          # Telegram signals of families that do not trade (intraday): off
    # AI plan step 5 (18 Oct 2026): a headline within this meaning-similarity of one from the last 12 h is stored as
    # its duplicate and skipped by every reader of the news (AI triggers, prompts, sentiment). Exact text if the HF
    # Space cannot embed. Threshold from 7 days of real headlines (bge-small, cosine).
    headline_dedupe_enabled: bool = True
    headline_dedupe_threshold: float = 0.90
    headline_dedupe_window_hours: float = 12.0
    # AI plan step 6 (18 Oct 2026): our own triage model scores headlines (relevance, event type, direction) from the
    # dedupe vectors; FinBERT + rules only when a vector is missing. analysis/headline_triage.py
    headline_triage_enabled: bool = True
    # Live swing book (execution/live_book.py): copies swing entries to a small Binance USD-M futures account.
    # "off" | "testnet" (testnet.binancefuture.com, fake money) | "live". Keys come from the environment only:
    # futures-enabled, withdrawals disabled, IP-restricted to this server.
    live_trading_mode: str = "off"
    binance_api_key: SecretStr | None = None
    binance_api_secret: SecretStr | None = None
    binance_testnet_api_key: SecretStr | None = None
    binance_testnet_api_secret: SecretStr | None = None
    live_max_balance_usdt: float = 20.0       # the bot treats the account as at most this, whatever it holds
    live_risk_pct: float = 0.015              # risk per trade
    live_max_risk_pct: float = 0.025          # Binance's minimum order may force more; refused above this
    live_max_open: int = 0                    # 0 = no limit
    live_max_leverage: int = 10
    live_daily_loss_pct: float = 0.06         # no new entries after losing this share of the capped balance today
    live_respect_regime_filter: bool = True   # real money skips wild-market / strong-trend signals even in shadow
    # Delta Exchange India (INR-settled perpetuals). Prefer this over Binance for tax (INR futures).
    # Modes: "off" | "shadow" (log intents from paper signals, no orders — works with Read key) | "live".
    # Live also requires delta_india_live_orders=True AND a Trading-permission key. Default is off.
    delta_india_mode: str = "off"
    delta_india_api_key: SecretStr | None = None
    delta_india_api_secret: SecretStr | None = None
    delta_india_base_url: str = "https://api.india.delta.exchange"
    delta_india_live_orders: bool = False     # second gate: even in mode=live, no orders until this is True
    delta_india_risk_pct: float = 0.01        # risk per mirrored trade of INR wallet
    delta_india_max_open: int = 3
    # Fallback only, not a setting (owner, 18 Oct 2026: market values come from live data). Every Delta sizing reads
    # the exchange's own INR-per-USD rate from the wallet (available_balance_inr / available_balance; 85.0 on 18 Oct).
    delta_india_usd_inr: float = 85.0
    # Testnet (cdn-ind.testnet.deltaex.org, no real money): scripts/delta_testnet_flow.py
    delta_india_testnet_api_key: SecretStr | None = None
    delta_india_testnet_api_secret: SecretStr | None = None
    delta_india_testnet_url: str = "https://cdn-ind.testnet.deltaex.org"
    # delta_india_mode = "testnet": mirror paper swing trades onto the DEMO account (fake money, real order flow)
    delta_testnet_risk_pct: float = 0.03       # same risk as the paper book, so demo results compare to paper
    delta_testnet_max_open: int = 10
    # Keep the demo copying paper swing trades even while the real-money book is live (owner, 18 Oct 2026: paper,
    # demo and live run side by side; test data is analysed from all three). The kill switch never stops the demo.
    # demo (testnet) copy of every swing trade: off (owner, 26 Oct 2026: "stop this trading, no use, demo doesn't
    # run with proper live market rate")
    delta_testnet_mirror: bool = False
    # Real-time prices over Delta India's WebSocket (mark price ~2 s + every trade); the 15 s candle poll stays as the
    # history source and the backup when the socket is quiet (owner, 18 Oct 2026)
    delta_ws_enabled: bool = True
    # Coins allowed on the REAL-MONEY book. Any other coin is paper + demo only until it is added here (owner, 18 Oct
    # 2026: new coins prove themselves in paper and demo before live).
    # 18 Oct 2026, owner: "try to add more coins" - TIA (+0.51R, positive every year but 29 trades) and gold (XAUT, small
    # stops) fit a Rs500 wallet; the rest of the Rs500-sized Delta list did not hold up (FIL -0.23R since 2025, BCH,
    # ZRO, ALT, EIGEN too few or flat)
    delta_live_coins: str = ("BTCUSDT,ETHUSDT,SOLUSDT,XRPUSDT,BNBUSDT,ADAUSDT,DOGEUSDT,AVAXUSDT,LINKUSDT,SUIUSDT,"
                             "TIAUSDT,XAUTUSDT")
    # Kill switch: ON = no new Delta orders (open ones are still protected and can be closed by the engine)
    delta_india_kill_switch: bool = False
    # Server-side backstop on Delta: the exchange stop trails the engine's profit lock by this many R, so an engine
    # outage cannot give back everything (the engine's 1h-close rule stays the primary exit)
    delta_india_backstop_r: float = 0.5
    # Automatic loss guard on the Delta book (live and testnet): no NEW orders once the wallet is this share below
    # the day's start (UTC), or below the floor. Open positions keep their stops. Rs500 trial: Rs50/day, stop at Rs350.
    delta_india_daily_loss_pct: float = 0.10
    delta_india_min_wallet_inr: float = 350.0
    # the floor follows the money put in: this share of deposits minus withdrawals (read from Delta); wins and
    # losses never move it (owner, 26 Oct 2026). 0 = use the fixed delta_india_min_wallet_inr
    delta_india_floor_frac: float = 0.5
    # money put in before Delta's deposit history starts (26 Oct 2026: the API listed the Rs300 deposit of 25 Oct but
    # not the opening Rs500 of 17 Oct). Deposits / withdrawals dated before delta_india_capital_since are taken to
    # be inside this base and ignored, so nothing is counted twice
    delta_india_capital_base_inr: float = 0.0
    delta_india_capital_since: str = ""
    # Kill rule + profit-withdrawal rule (execution/capital_rules.py; owner 30 Oct 2026: "this will come after i add
    # more than 10k ... with 500-800 i am testing it"): ENFORCE once money put in >= delta_india_rules_from_inr;
    # below it they only report (test mode). Kill: after delta_india_kill_after_trades live trades with the book's
    # profit (wallet - money put in) below zero, no new live entries until delta_india_kill_rule_ack = the trip id.
    # Profit: each month half of last month's profit is due to be withdrawn and is not traded with until it is.
    delta_india_rules_from_inr: float = 10000.0
    delta_india_kill_after_trades: int = 100
    delta_india_withdraw_share: float = 0.5
    delta_india_kill_rule_ack: str = ""
    # Leverage set on Delta before every live entry: the highest that keeps liquidation >= 2x the stop distance away,
    # never below this (owner, 17 Oct 2026) and never above 10x. Swing stops <= 8% -> 6-10x in practice.
    delta_india_min_leverage: int = 5
    # 18 Oct 2026, owner: "i know amount 3% risk, but try to fit some more coins". When 3% buys less than one contract,
    # take ONE contract if that risks at most this share of the wallet (0 = never round up). Same rule on paper.
    # one Delta contract may be taken when 3% buys less than one, if that contract risks at most this share of the wallet.
    # 5% -> 10% (owner, 21 Oct 2026: "try ... on this Rs500, if this becomes zero also no issue"): DOGE and AVAX
    # (one contract ~Rs43, ~9% of Rs475) join ADA/XRP/SUI/TIA/gold - the Rs1,000 coin set; ~45% more live trades in
    # the simulator (scripts/live_sim.py), worst 3-month window Rs300, the Rs250 floor never hit
    delta_india_round_up_risk_pct: float = 0.10
    # Spread / depth guard before a real-money market entry (execution/entry_guard.py, 19 Oct 2026). Normal spreads on
    # the live coins are 0.00-0.09%; the guard is for abnormal books, not a filter on ordinary trades.
    # Channel-style bracket, paper research only (analysis/bracket_book.py, owner 21 Oct 2026): every logged signal
    # gets a virtual -5% stop / +1..+10.7% four-target trade, tracked on 1m bars; no orders, no paper wallet
    bracket_paper_enabled: bool = True
    # candidates: every non-live strategy paper-traded with live-style exits and a promotion scorecard
    # (analysis/candidate_book.py; owner 26 Oct 2026: "only paper, no changes for live")
    candidate_book_enabled: bool = True
    # Live move detector (analysis/impulse.py; owner 30 Oct 2026): alerts + paper tracks only. The AI reads each minute's
    # moves with live news (web-search model, role "briefing"); impulse_ai_daily_cap keeps it inside the free tier.
    impulse_enabled: bool = True
    impulse_alerts: bool = True
    impulse_ai_daily_cap: int = 40
    # support / resistance setups for the same bracket on every watchlist coin, labelled with news and sentiment
    # (analysis/level_signals.py); and the wallet view: fixed margin per trade at fixed leverage, skipped only when
    # the paper wallet has no free margin - no risk rules (owner, 21 Oct 2026: "keep wallet limit not risk")
    bracket_levels_enabled: bool = True
    bracket_wallet_inr: float = 10000.0
    bracket_margin_inr: float = 500.0
    bracket_leverage: float = 5.0
    # delta-hedged straddles on Delta India options, paper research only (analysis/vol_book.py; owner 22 Oct 2026:
    # "delta trading and hedging ... implement it in system and paper trade", chose sell vs buy volatility)
    vol_paper_enabled: bool = True
    vol_paper_underlyings: str = "BTC,ETH"
    vol_notional_usd: float = 1000.0
    vol_hedge_band: float = 0.10
    delta_india_max_spread_pct: float = 0.5
    delta_india_max_slippage_r: float = 0.10
    # 14 Oct 2026 owner: strong-confidence intraday trades in paper too, with their own limits so they cannot crowd
    # out the swing book: confidence >= intraday_min_confidence, at most intraday_max_open open, margin <= 10%
    paper_open_families: str = "swing"          # production: "swing,intraday" on /settings (owner 14 Oct)
    intraday_min_confidence: float = 0.85
    intraday_max_open: int = 2
    intraday_margin_cap_frac: float = 0.10
    intraday_min_timeframe_minutes: int = 60     # owner: no 15m trades, 1 hour minimum
    # The 60-minute "flat or losing -> close" rule cut trades at small losses; off unless asked for.
    smart_60m_enabled: bool = False
    candle_refresh_enabled: bool = True
    profit_lock_enabled: bool = True
    profit_lock_at_pct: float = 0.5
    profit_lock_to_pct: float = 0.35
    profit_lock_trail_pct: float = 0.15
    # Default OFF — this changes real paper-trading risk behaviour, unlike
    # everything else in this block. Review finding (28 Sep): a flat
    # profit_lock_at_pct usually arms BEFORE the runner-trail's own
    # activation (activate_at_r, in R), so profit-lock tightens the stop
    # first every time and the trail's "ride to 2R" branch never fires —
    # almost every winner gets walked down to a small locked gain instead
    # of being allowed to run. On: profit-lock only arms once price has
    # passed max(profit_lock_at_pct, 1.3x the trail's own activation
    # distance for that position), so the trail gets first look. Off
    # (default): behaviour is byte-for-byte identical to before this
    # setting existed. See Position.apply_profit_lock.
    profit_lock_defers_to_trail_enabled: bool = False
    # Deal scanner (analysis/deal_scanner.py): signals on the same tick are
    # taken best first; an open trade whose target pays >= premium_roe_pct on
    # margin fills the book until it closes.
    premium_roe_pct: float = 50.0
    premium_fills_book: bool = True
    protections_enabled: bool = True
    session_filter_enabled: bool = True
    session_start_utc: int = 7
    session_end_utc: int = 17
    session_weekdays_only: bool = True
    daily_loss_limit_pct: float = 3.0
    max_same_direction_positions: int = 2
    # v2 setups (analysis/v2_setups.py) run live in shadow every 5 minutes:
    # recorded and resolved with the backtest's fill rules, never traded.
    v2_shadow_enabled: bool = True
    v2_shadow_minutes: int = 5
    # The server downloads the v2 test data from data.binance.vision itself
    # (it can reach Binance; the owner's laptop is not needed) and re-runs
    # the v2 backtest daily at this UTC hour. Results on /v2.
    v2_backtest_enabled: bool = False           # timed out at 90 min every day; analysis/lab replaced it
    v2_backtest_years: float = 2.0
    v2_backtest_hour_utc: int = 2
    v2_lake_dir: str = "data/lake"
    v2_reports_dir: str = "data/reports"
    v2_backtest_timeout_minutes: int = 90   # 7 coins x 2 years x 12 variants at nice 19
    v2_backtest_download: bool = False     # Use existing lake data without stalling on remote download
    # The database keeps this many days; older rows go to gzipped JSON files
    # under cold_storage_dir (storage/cold_storage.py), never deleted outright.
    db_retention_days: int = 365
    cold_storage_dir: str = "data/archive"
    # 28 Oct 2026, owner: "market movers page and news ... last updated 1d 6h ago, i want it on 30 min basis". The
    # 18 Oct limits (every 3 h, only after a 3% move, 4 a day) left it a day stale; Gemini flash-lite has 500 a day.
    move_attribution_minutes: int = 120          # 3-tier AI revamp: every 2h instead of 30m
    move_attribution_window_hours: int = 12
    move_attribution_min_move_pct: float = 4.0   # explain only real >= 4% moves in 4h
    move_attribution_top_n: int = 4              # on a calm half hour the biggest movers are explained anyway
    move_attribution_daily_cap: int = 12
    # Reviewing what is already open.
    #
    # A losing position has to keep earning the right to stay open: the local
    # read of the market plus a bounded model adjustment must clear 75%, or it
    # closes now rather than waiting for the stop. That can only ever close a
    # trade EARLIER, never hold one past an exit that already fired.
    #
    # Thirty seconds is the tick; five minutes is the review. No market
    # reconsiders itself twice a minute, and without the gap a single position
    # open for two hours would be 240 reviews.
    position_review_enabled: bool = True
    position_review_interval_seconds: int = 300

    # What to do with a losing position when no model answers.
    #
    # Two defensible answers and they fail in opposite directions. Falling
    # back to the local read keeps trading through a provider outage, at the
    # cost of holding positions a model might have closed. Closing honours
    # "keep the loss to a minimum" literally, at the cost of booking real
    # trades because of an API problem — a Groq hiccup at 3am shuts the book.
    #
    # Set to close, on instruction. The local read is still what decides
    # everything else; this is only the tie-break for the case where the half
    # that was asked for cannot be obtained.
    position_review_close_on_outage: bool = True
    # A model-driven close must be said twice in a row (the next review, about
    # 5 min later). The 22-25 Sep log flipped hold/close 18 times in 52 reviews;
    # LLM verdicts flip between adjacent steps, one vote is noise. The stop
    # still protects the position while the second vote is pending.
    position_review_confirm_close: bool = True
    # The two votes must be at least this far apart, and no model-driven
    # close happens in a position's first minutes (research: 2 votes >= 15 min
    # apart, minimum hold 2 x 15m bars before any discretionary close).
    position_review_confirm_gap_minutes: int = 10
    position_review_min_hold_minutes: int = 30

    # A winning position is reviewed less often than a losing one. It is not
    # deciding whether to exist — the trail already bounds what it can give
    # back — it is only choosing how much rope that trail gets, and a trail
    # distance that is roughly right is worth very little less than one that
    # is exactly right. Fifteen minutes keeps the model in the loop on every
    # trade, as instructed, without paying loser rates for it.
    position_review_interval_seconds_winning: int = 900

    # Reviewing a position that is still open is its own job, and a cheaper
    # one than it looks. The score is already 75% settled by the local read of
    # price, time and distance to the stop; the model supplies a bounded
    # +0.10/-0.15 nudge on top. That is a quick market read, not deep
    # reasoning, and putting it on the post-mortem chain would cost about
    # Rs 2,000 a month on its own — the whole budget, before the post-mortems
    # and the research pass it would be sharing with. Flash does the same job
    # for about Rs 400, with the free tier behind it.
    # Where a self-hosted model answers, if there is one. Empty means there
    # is not, and every chain that names ollama simply skips it — so this one
    # setting is the whole on/off switch and nothing else has to change.
    #
    # The engine runs on EC2 and the model runs at home, so this is a
    # Tailscale hostname rather than localhost. That the laptop might be
    # asleep is not a problem to solve: it is the first entry in a chain, and
    # an unreachable first entry is what the rest of the chain is for.
    ollama_base_url: str = ""
    # Hugging Face Space endpoint (e.g. https://user-space.hf.space) and optional token.
    hf_base_url: str = ""
    hf_space_repo: str = ""
    kaggle_username: str = ""                   # scripts/kaggle_finetune.py: free GPU fine-tuning
    kaggle_key: SecretStr | None = None
    llm_call_log: bool = True                   # every AI call's prompt and answer -> data/llm_calls/ (training data)                     # e.g. "dhruvdp/dhruv-llm": where scripts/hf_space_deploy.py uploads
    # Our own Hugging Face Space (huggingface_space/, Gradio + ZeroGPU, free): the last fallback for the search
    # roles. Called with the saved HF token (a private Space needs it); hf_space_api_key only if the Space sets
    # its own SPACE_API_KEY secret.
    hf_space_api_key: SecretStr | None = None
    hf_space_timeout_seconds: int = 240
    # JSON overrides for collectors/llm_budget.py's free-tier limits, e.g.
    # {"groq/openai/gpt-oss-120b": {"rpm": 30, "rpd": 1000, "tpm": 8000, "tpd": 200000}}
    llm_limits: str = ""
    hf_api_token: SecretStr | None = None

    # Scoring a headline is a short structured classification — a number, a
    # confidence and one tag from a closed list. That is the shape of work a
    # small local model does well and a frontier model is wasted on, and at
    # a few hundred headlines a day it is also the one that would cost the
    # most through a metered API. Local first, and the free tiers behind it.
    llm_chain_news_scoring: str = (
        "groq:qwen/qwen3.8-27b, gemini:gemini-3.5-flash-lite, groq:openai/gpt-oss-20b, "
        "openrouter:nvidia/nemotron-3-ultra-550b-a55b:free")

    # Groq leads, not the laptop: this call sits inside the 30-second paper
    # tick with a 12-second budget, and an 8B model on the i5 needs 10-25 s
    # just to read the prompt. gemini-2.5-* is being shut down in October.
    llm_chain_position_review: str = (
        "groq:openai/gpt-oss-20b, gemini:gemini-3.1-flash-lite, openrouter:nvidia/nemotron-3-ultra-550b-a55b:free")

    # weekly, low volume, batch: Sonnet not Opus (cost), Gemini Pro free tier, Groq when neither key is saved
    llm_chain_research: str = (
        "anthropic:claude-sonnet-5-5, gemini:gemini-3.8-flash, groq:openai/gpt-oss-120b")

    # Precedent-based event context (28 Sep) — NOT a price-direction
    # forecaster; the owner was told plainly no detector stack here can
    # promise that, and agreed. For an upcoming calendar event, a web-search
    # model looks up real historical precedent (same category, same US
    # administration), OUR OWN Binance Parquet lake measures what actually
    # happened around those precedent dates, and a second AI call
    # characterises the pattern grounded in those real numbers. Advisory
    # only: clamped through the exact same penalty-bucket scale as
    # calendar_caution above (see analysis/event_precedent.py), never
    # raises confidence, never lowers the entry bar. Genuinely rare — a
    # handful of AI calls a year, cached per event occurrence. Off by
    # default, shadow-first like every other AI-touching feature here.
    event_precedent_enabled: bool = False
    # How far ahead an event has to be before the job researches it.
    event_precedent_lookahead_days: int = 7
    # A brief may only touch anything live once at least this many
    # precedent occurrences had real measured market data behind them — one
    # data point is an anecdote, not a precedent.
    event_precedent_min_sample_size: int = 2
    # The "take longer time trades" half of the ask: when a usable brief is
    # active and a signal already clears the normal confidence bar on its
    # own, the paper engine may use this hold-time ceiling instead of
    # paper_max_hold_minutes for that one trade. Stop-loss and position
    # sizing are never touched — only the hold-time ceiling changes. Off
    # by default even when event_precedent_enabled is on, so turning the
    # research pipeline on does not by itself change trading behaviour.
    event_precedent_extended_hold_enabled: bool = False
    event_precedent_extended_hold_minutes: int = 4320   # 3 days
    llm_chain_event_precedent: str = (
        "groq:openai/gpt-oss-120b+search, groq:openai/gpt-oss-20b+search")

    # Market Data & External APIs
    twelvedata_api_key: str | None = None
    twelvedata_symbols: str = "XAU/USD,XAG/USD,WTI/USD"
    coindcx_poll_interval_seconds: int = 30
    coingecko_api_key: str | None = None
    coingecko_poll_interval_seconds: int = 60
    cryptopanic_auth_token: str | None = None
    cryptopanic_poll_interval_seconds: int = 300

    # Crypto & Commodities Watchlist
    crypto_watchlist_seed: str = (
        "btcusdt,ethusdt,solusdt,bnbusdt,dogeusdt,xrpusdt,adausdt,avaxusdt,linkusdt,suiusdt,bchusdt"
    )
    crypto_kline_interval: str = "1m"
    crypto_timeframes: str = "15m,30m,1h,4h,1d"
    binance_ws_enabled: bool = False
    # Per-collector switches, editable on /settings (config/overrides.py).
    # binance_only_mode overrides all three to off.
    coindcx_enabled: bool = False               # matched 0 watchlist symbols: polling for nothing
    coingecko_enabled: bool = True
    twelvedata_enabled: bool = True
    binance_klines_enabled: bool = True
    binance_klines_seconds: int = 60
    # Delta Exchange India as the live market-data venue (INR-settled futures).
    # When delta_only_mode is on, Binance/CoinDCX/CoinGecko/Twelve Data collectors
    # are forced off and candles + mark prices + swing bars come from Delta only.
    delta_india_data_enabled: bool = True
    delta_klines_seconds: int = 60
    delta_only_mode: bool = True              # hold Binance live data; use Delta only

    # One source of truth, for measuring the engine rather than the plumbing.
    # Binance klines carry candles, depth and — in this mode — the price too,
    # so price and candles cannot disagree. A gold signal once published a 43%
    # target because a ticker feed wrote $0.00004 over a $4,341 price and
    # poisoned the candle the ATR was measured from; one source removes that
    # whole class of failure. Turns off CoinDCX, CoinGecko, Twelve Data and
    # the news feeds. Ignored when delta_only_mode is on.
    binance_only_mode: bool = False

    # A tick further than this from the running price is a feed fault, not a
    # move. Nothing legitimate gaps 60% between two polls of a liquid pair,
    # and the cost of believing one bad print is a signal built on it.
    max_price_jump_pct: float = 0.60

    # Data-source health (CRY-004). Each feed records its last success, error
    # count and latency. A feed goes stale after its own poll window (three
    # missed polls) or this default, degraded when a fetch is slower than
    # source_health_degraded_latency_ms or at least half the symbols fail,
    # and erroring after source_health_error_threshold consecutive failures.
    # The notifier hook stays off until source_health_notify_enabled is set.
    source_health_stale_after_seconds: float = 180.0
    source_health_degraded_latency_ms: float = 5000.0
    source_health_error_threshold: int = 3
    source_health_partial_fail_ratio: float = 0.5
    source_health_notify_enabled: bool = False

    # Ceiling on a published target. The level policy derives distance from
    # ATR and has a floor but no roof, so a corrupted ATR produced a 43.5%
    # scalp target with a 36-minute horizon. Past this the setup is not
    # improbable, it is evidence something upstream is broken: refuse it.
    max_target_pct: float = 0.15

    # Strategy & Conviction defaults (Managed in DB via /settings)
    min_confidence: float = 0.65
    max_stake_pct: float = 0.03
    bank_size: float = 10000.0
    signal_cooldown_minutes: int = 10
    crypto_min_confidence: float = 0.60
    counter_trend_short_min_confidence: float = 0.80
    crypto_signal_cooldown_minutes: int = 45
    crypto_snapshot_interval_seconds: int = 120
    crypto_alert_telegram: bool = True
    crypto_volume_spike_enabled: bool = True
    crypto_htf_filter_enabled: bool = True
    binance_oi_enabled: bool = True
    # When true, GET / redirects to the OB Flow Terminal instead of /command.
    # Off by default so the four-hub portal stays primary until cutover (Sprint 15).
    ob_primary_at_root: bool = False
    # OB terminal: nightly 50d range baselines (Binance daily klines). Off by default.
    ob_baselines_job_enabled: bool = False
    # OB terminal: 1m flow snapshots for /api/v1/flow/replay. Off by default.
    ob_flow_snapshot_enabled: bool = False
    # OB terminal: sync detected 5m zones into ob_zones. Off by default.
    ob_zones_sync_enabled: bool = False
    # OB terminal: Binance USD-M aggTrade + depth20@100ms (split WS URLs). Off by default.
    ob_binance_futures_ws_enabled: bool = False
    ob_binance_futures_ws_max_symbols: int = 40
    # Optional mark/funding on /market/stream (REST klines already poll spot depth).
    ob_binance_futures_mark_price_enabled: bool = False
    # OB terminal: Bybit V5 linear tickers WS for live OI + funding. Off by default.
    ob_bybit_oi_ws_enabled: bool = False
    ob_bybit_oi_ws_max_symbols: int = 40
    orderflow_enabled: bool = True
    high_conviction_only: bool = False
    # Research phases 2-3 (27 Sep): Binance's free public liquidation and
    # trade streams, subscribed alongside the klines the socket already
    # carries — no extra connection, no key. Purely observational for
    # now: nothing in the signal engine reads state.liquidations or
    # state.large_trades yet, only /api/pipeline shows them. Off does not
    # take effect until the next reconnect, same as the kline interval.
    binance_liquidation_stream_enabled: bool = False
    binance_large_trade_stream_enabled: bool = False
    # Mirror review (27 Sep): for every fired signal, also synthesise the
    # opposite-direction candidate and give the AI reviewer a second look at
    # it in parallel. A candidate that isn't already strong enough to open
    # on round 0 is tracked and re-reviewed as the market moves, up to
    # mirror_review_max_rounds more times, before it wins, is rejected, or
    # times out against its own timeframe. Off by default — this changes
    # trading behaviour (a signal can now be held instead of opened
    # immediately), unlike the purely observational phases above.
    mirror_review_enabled: bool = False
    # Two separate switches on purpose. mirror_review_enabled turns on the
    # generation/tracking/review machinery itself (mirrors get built,
    # reviewed, and their trail shows up on the Signals page); this one
    # separately decides whether a candidate that wins its round is allowed
    # to actually queue a paper trade. Off (default): a winning candidate is
    # logged and its review trail shows "Not traded — mirror trading switch
    # is off" instead of opening anything — lets the feature run and be
    # watched with zero effect on real paper trades until this is flipped
    # on too. Has no effect while mirror_review_enabled is False.
    mirror_review_can_trade: bool = False
    # A tracked candidate is only re-reviewed once its local confidence has
    # moved by at least this much since its last AI review.
    mirror_review_confidence_delta_threshold: float = 0.05
    # A tracked candidate is only re-reviewed once at least this fraction of
    # its own timeframe has elapsed (e.g. 0.33 of a 1h signal is 20 minutes).
    mirror_review_min_elapsed_pct: float = 0.33
    # Hard cap on re-reviews per candidate after the initial round-0 review
    # (so at most 1 + mirror_review_max_rounds AI calls per candidate).
    mirror_review_max_rounds: int = 2
    # +/- range used to jitter the mirror candidate's target/stop distances
    # away from an exact mechanical reflection of the original.
    mirror_target_jitter_pct: float = 0.20
    # A single trade at or above this notional (USDT) is flagged as
    # "large" — a free, crude proxy for a big (possibly institutional)
    # participant. BTCUSDT trades often several times a second; this
    # threshold is what keeps almost all of them from ever reaching the
    # store's lock, let alone memory.
    large_trade_notional_usd: float = 50000.0

    # Paper Trading defaults (Dynamically managed in DB via PaperTradingConfig)
    paper_trading_enabled: bool = True
    paper_starting_wallet: float = 5000.0
    paper_target_wallet: float = 10_000_000.0      # effectively never: profit is withdrawn instead (sweep below)
    # Owner plan (7 Oct 2026): each time paper equity reaches paper_sweep_at, withdraw paper_sweep_amount (INR) from
    # free cash and keep trading. 0 = off. Withdrawals are rows in paper_withdrawals.
    # Charge real funding from Delta India's 8-hourly rates (analysis/funding.py) instead of the flat estimate
    paper_real_funding: bool = True
    paper_sweep_at: float = 10000.0
    paper_sweep_amount: float = 2500.0
    paper_leverage: float = 10.0
    paper_stop_pct_of_margin: float = 0.20
    paper_reward_risk: float = 2.0
    paper_min_confidence: float = 0.70
    paper_max_concurrent: int = 3
    paper_max_hold_minutes: int = 240
    paper_scaled_sizing: bool = True
    paper_trailing_enabled: bool = True
    paper_scaled_leverage: bool = False
    paper_ladder_enabled: bool = False
    paper_ladder_tight: bool = False
    paper_max_leverage: float = 25.0
    paper_tick_interval_seconds: int = 30
    paper_usdt_inr: float = 102.0
    paper_alert_telegram: bool = True

    # Dual-Mode Trading Engine (Intraday Scalp vs Delivery Swing)
    intraday_leverage: float = 10.0                 # 5x to 15x leverage
    delivery_wallet_allocation_pct: float = 8.0     # 5% to 10% of shared wallet
    delivery_leverage: float = 2.0                  # 1x to 3x swing leverage
    max_concurrent_intraday: int = 3                # Max simultaneous active intraday trades
    consecutive_loss_cooldown_minutes: int = 60     # Adaptive cooldown on 2 losses (60m-180m)
    anti_flip_cooldown_minutes: int = 90

    # Ingest / API Auth & Security
    api_auth_token: str = ""
    api_rate_limit_requests: int = 120
    api_rate_limit_window_seconds: int = 60
    api_auth_rate_limit_requests: int = 10
    api_auth_rate_limit_window_seconds: int = 300
    sentiment_ingest_token: str = ""
    # Comma-separated proxy addresses whose X-Forwarded-For is believed.
    # Empty = none, which is right while nothing sits in front of :8080.
    trusted_proxy_ips: str = ""
    sentiment_feeds_enabled: bool = True
    # Headlines from the news scorer -> CryptoState.sentiment_score, every 5 min.
    news_sentiment_enabled: bool = True
    # RSI divergence detector. It never fired before (window too short); now
    # that it can, it trades against trends. Off until it passes the null test.
    rsi_divergence_enabled: bool = False
    # Longs only above the 20-day average, shorts only below it.
    daily_trend_filter_enabled: bool = True
    # No new paper trades around FOMC / CPI / NFP / PCE / PPI releases, or for
    # an hour after confidently scored high-impact news (war, tariffs, rates).
    event_blackout_enabled: bool = True
    # During an event window, trade with the AI's bull/bear read of it
    # (analysis/event_bias.py) instead of pausing everything.
    # OFF since 18 Oct 2026: the AI briefing tone pointed the wrong way (risk-on -> BTC -0.39% next 24 h, risk-off
    # -> +0.20%, right 29-38% of the time, 52 six-hour blocks), while swing entries inside release windows lost
    # (-0.73R, 11 trades 2022-2025) and holding THROUGH releases was fine (+0.42R, 508). A pause is a plain skip.
    event_bias_mode: bool = False
    # Research phase 1 (27 Sep): soften confidence during structural
    # institutional-flow windows — rebalancing, options/futures expiry,
    # thin weekend liquidity (analysis/event_calendar.caution). Never a
    # veto, and separate from event_blackout_enabled above, which is
    # FOMC/CPI/NFP specifically.
    calendar_caution_enabled: bool = True
    fear_greed_refresh_minutes: int = 60
    crypto_max_stake_pct: float = 0.02
    use_finbert: bool = False
    crypto_auto_execute: bool = False

    # ── World news + sentiment engine (plan W14, Oct 2026) — master + parts DEFAULT OFF ──
    news_engine_enabled: bool = True
    news_collector_economic_calendar_enabled: bool = False
    news_collector_central_bank_rss_enabled: bool = True
    news_collector_us_treasury_fred_enabled: bool = False
    news_collector_polymarket_odds_enabled: bool = True
    news_collector_kalshi_odds_enabled: bool = True
    news_collector_binance_liquidations_enabled: bool = True
    news_collector_defillama_enabled: bool = True
    news_collector_cross_asset_prices_enabled: bool = True
    news_collector_regional_rss_enabled: bool = True
    news_collector_gdelt_15m_enabled: bool = True
    news_event_resolver_enabled: bool = True
    news_classifier_enabled: bool = False
    news_reaction_tracker_enabled: bool = False
    news_sentiment_indices_enabled: bool = False
    news_impulse_linker_enabled: bool = False
    news_portal_widgets_enabled: bool = True
    news_engine_feeds_monitor: bool = False   # see scheduler/runner.py _event_monitor_job (31 Oct 2026)
    news_study_mac_enabled: bool = False
    news_paper_stop_reverse_enabled: bool = False
    news_paper_fed_reaction_enabled: bool = False
    news_paper_event_template_enabled: bool = False
    news_paper_risk_radar_enabled: bool = False
    fmp_api_key: SecretStr | None = None
    fred_api_key: SecretStr | None = None
    acled_api_key: SecretStr | None = None
    acled_email: str = ""
    news_gdelt_worker_enabled: bool = False

    @property
    def prediction_timeframes(self) -> list[str]:
        """Return list of active prediction timeframes."""
        return [t.strip().lower() for t in self.crypto_timeframes.split(",") if t.strip()]


settings = Settings()
