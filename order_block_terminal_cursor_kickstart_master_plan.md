# Order-Block Quantitative Terminal — Cursor Kickstart Master Plan

> **How to use this file in Cursor:**
> 1. Save this file as `CURSOR_KICKSTART_MASTER_PLAN.md` in your workspace root.
> 2. Open **Cursor Agent / Composer** and paste the **Kickstart Prompt** from Section 1 below, referencing `@CURSOR_KICKSTART_MASTER_PLAN.md`.
> 3. Execute **Phase 0 -> Phase 5** sequentially so Cursor audits your local routes first, stabilizes feeds/LLMs, builds the shared quant core, wires the primary Order-Block.com UI, and verifies offline tests.

---

## 1. Copy-Paste Cursor Kickstart Prompt

```text
Read @CURSOR_KICKSTART_MASTER_PLAN.md completely.

We are overhauling BOTH our Crypto (`crypto-signal-engine`) and NSE F&O trading repositories around a unified Order-Block.com institutional flow terminal (Primary UI), with Bookmap 20-level depth as Popover Tab 2 and RRG Rotation Radar as an optional Page 1/2 toggle.

Rules:
- NEVER weaken or bypass CRY-002 dual-flag live-trading safety locks (paper-only by default).
- NEVER break TRD-002 (`/integration/v1`) loopback contracts consumed by Jarvis (`dhruv-ai`).
- NEVER pipe private balances/positions to free-tier LLMs.
- Keep NSE and Crypto backends independent; share only `ob-quant-core` and `ob-terminal-ui`.

Start with PHASE 0 ONLY:
1. Inspect our local `crypto-signal-engine` and NSE workspaces, all routes/templates, collectors, and `make check` baseline.
2. Generate `ROUTE_INVENTORY.md` mapping every legacy page/route to our 5 target routes (`/`, `/sentiment`, `/book`, `/audit`, `/system`), Global Overlay, or `DEPRECATE`.
3. Cross-check the 18 missing fields in Section 4 against what is already present locally.
4. Stop and wait for my confirmation before editing application code.
```

---

## 2. High-Level Architecture & 5-Page Consolidation

### Decoupled Multi-Market Topology
- **Two Independent Python Backends:** `crypto-signal-engine` (`aiohttp`, 24/7 UTC) and the NSE backend (IST `09:15–15:30`, NSE holidays, daily OAuth/TOTP) remain separate processes.
- **One Shared Quant Package (`ob-quant-core`):** Deterministic 50d CA-adjusted Strength scoring, closed 5m Order-Block detection, 22-bin footprint + CVD (`Δ`) + OI Build-Up classification, unified `CONV` (0–100), Pick Gates, and 3-tier AI sentiment/budget routing.
- **One Shared Static UI (`ob-terminal-ui`):** Compiled once, mounted by both backends, dynamically configured via `GET /api/v1/meta` (`₹` vs `$`, `IST` vs `UTC`, NSE Sectors vs Crypto Narratives).

### Strict 5-Page Route Map (+ 2 Global Overlays)

| Route | View Name | Replaces / Consolidates | Core Data Binding |
| :--- | :--- | :--- | :--- |
| **`/`** | **Order-Block Flow Terminal** *(Primary Design)* | Price tables, gainers/losers, watchlists, sector heatmaps, intraday screeners, breadth charts | `WS /ws/flow` (500ms ticker diffs + 2s Top-40 footprints) + `GET /api/v1/flow/replay` |
| **Overlay 1** | **Candlestick OB Popover** *(Tab 1: 5m OHLC + OB + AI; Tab 2: Bookmap 20-Depth)* | Per-symbol detail pages, indicator chart views | `GET /api/v1/ob/{symbol}` + 20-level depth slice |
| **Overlay 2** | **`Cmd+K` Command Palette + Top-Picks Right Rail** | Quick quote lookups, static top-pick tables | Client index hydrated from `/ws/flow` |
| **`/sentiment`** | **AI News & Sentiment Command Hub** | News tabs, CryptoPanic widget, Fear & Greed, Macro Sentinel logs, NSE circulars | `GET /api/v1/sentiment/wire`, `/catalysts`, `/budget` |
| **`/book`** | **Paper Book & Execution Journal** | Paper positions, open trades, order logs, P&L calendar, slippage/fee reports | `GET /api/v1/paper/book`, `/journal/calendar`, `POST /journal/entries` |
| **`/audit`** | **Strategy Audit, Backtest & Method Lab** | Signal audit tables, win-rate breakdowns, strategy registry, backtests, shadow 15m alerts | `GET /api/v1/audit/scoreboard`, `/strategies/registry`, `POST /backtest/export` |
| **`/system`** | **Feeds, Health & System Control** *(Admin-Gated)* | `/settings`, `/health`, collector toggles, watchlist editor, broker OAuth/TOTP, Jarvis bridge | `GET /api/v1/system/health`, `POST /api/v1/system/config` (`API_AUTH_TOKEN`) |

---

## 3. Primary UI Design Spec (Order-Block.com Dark Terminal)

### Design Tokens
- **Void Background:** `#040709` with subtle radial emerald (`rgba(20,184,114,0.06)`) and crimson (`rgba(255,59,92,0.055)`) atmosphere.
- **Panel / Card Surface:** `#080d11` / `#091014`, hairline borders `rgba(148,163,184,0.14)`.
- **Bullish Accent:** `#22f09a` (emerald) | **Bearish Accent:** `#ff3b5c` (crimson) | **Event-Risk / Historical Levels:** `#f59e0b` (amber) | **VWAP / Reference Lines:** `#38bdf8` / `#3b82f6`.
- **Typography:** `Inter` (UI chrome) + `JetBrains Mono` (`font-variant-numeric: tabular-nums`) for all prices, ranks, percentages, and footprints.

### Page 1 (`/`) Layout Breakdown (60 FPS Canvas + DOM Hybrid)
1. **Top Beeswarm Breadth Strip (`74px`):** `-4%` to `+4%` dot distribution with glowing extreme-mover trails, Lagging vs. Leading Sector markers, and `BULLISH` / `BEARISH` counters.
2. **Left Non-Linear Y-Axis & Sector/Narrative Pills:** `+5%` down to `-3%` shaped power-curve scale (`pow(mag / maxRange, 0.56)`), clickable Sector/Narrative cards with 11-segment green/red breadth bars.
3. **Center 210-Instrument Flow Heatmap & Ranking Spine:** Offscreen-cached pixelated density cloud + 210 intraday trajectories + central vertical ranking spine + glowing `[ ]` Top-20 selection brackets + animated fiber-optic Bezier connectors.
4. **Right 4-Column Asymmetric Tiered Cards:** Grid `0.72fr 0.88fr 1.08fr 1.48fr` (`#13–20`, `#08–12`, `#04–07`, and Top 3 Picks with corner brackets, 2-letter badge, 5-dot `CONV`, OI build-up tag, and 22-bin volume-profile canvas).
5. **Interactive Popover & Optional Add-Ons:**
   - Clicking/hovering any card or scrubbing the spine illuminates its full `09:15–15:30` path and opens the **Candlestick OB Popover** (Tab 1: 5m OHLC + OB zones + `S1–S4`/`R1–R4` + VWAP + `OI` + `Δ` + AI Catalyst; Tab 2: Bookmap 20-Level Heatmap & Volume Bubbles).
   - Optional 1-click toggle on Page 1 / Page 2 switches to **RRG Rotation Radar (`JdK RS-Ratio` vs `RS-Momentum`) + Smart-Money Market Tide**.

---

## 4. The 18 Missing / Overlooked Data Fields & Acquisition Plan

| # | Missing Field(s) | Priority | NSE Acquisition / Formula | Crypto Acquisition / Formula |
| :--- | :--- | :--- | :--- | :--- |
| 1 | **`oi_change_pct` & `oi_buildup_label`** (`LONG/SHORT BUILD-UP`, `COVERING`, `UNWINDING`) | **P0** | DhanHQ/Upstox Near-Month Futures OI vs prior-day EOD OI | Bybit V5 linear WS `tickers.{symbol}` (100ms OI) + Binance hist baseline |
| 2 | **`cumulative_delta_qty` (`Δ`) & `vwap_side`** | **P0** | Quote-side tick rule (`ltp >= ask` -> `+ltq`, `ltp <= bid` -> `-ltq`), formatted in `L`/`K` | Exact Binance `@aggTrade` taker flag (`orderflow.py`) |
| 3 | **`rank_ex_zero_count` (`#1/80 ex-0`)** | **P1** | Count of directional stocks with `strength_score > 0` per side | Count of directional perps with `strength_score > 0` per side |
| 4 | **`gate_rule_status` & `gate_reason`** | **P0** | 6-step gate: `>2x` -> 5m OB + `R:R>=1.5` -> Event Risk -> F&O Ban -> Sector Cap `<=2` -> Top 3 | 6-step gate: `>2x` -> 5m OB + `R:R>=1.5` -> Event Risk -> Wall Veto -> Narrative Cap `<=2` -> Top 3 |
| 5 | **`conv_score` (`0–100`) & `conv_dots` (`1–5`)** | **P0** | `35% Strength + 20% OI + 15% VWAP/Δ + 15% R:R + 15% AI` (`0` on any veto) | Same unified formula + `scalp_levels.py` cost-floor & funding alignment |
| 6 | **`historical_levels` (`S2–S4` / `R2–R4`)** | **P1** | Pre-open PDH/PDL, session open, unfilled gaps, 5d 5m swing pivots | 00:00 UTC PDH/PDL + prior 4h/15m swing liquidity |
| 7 | **`ob_zone_history[]` (`ACTIVE/MITIGATED/INVALIDATED`)** | **P1** | Persist all intraday 5m OBs in `ob_zones`; invalidate on far-edge close | Same closed 5m OB state machine in `ob-quant-core` |
| 8 | **`avg_daily_move_50d` (CA-adjusted)** | **P0** | 50d daily OHLCV + NSE `corporateActions` + `>4x` median outlier filter | 50d Binance daily klines rolling range at `00:00 UTC` |
| 9 | **`footprint_22bins[22]` + `resting_depth_20lvl`** | **P0** | 22-bin intraday volume + DhanHQ Twenty-Depth WS (50 symbols) | 22-bin `aggTrade` profile + Binance `@depth20@100ms` (Top 40) |
| 10 | **`sparkline_1m_close[]`** | **P2** | Rolling 45 normalized 1m/5m closes in `/api/v1/ob/{symbol}` | Rolling 45 normalized 1m/5m closes in `/api/v1/ob/{symbol}` |
| 11 | **`top_picks_rail_cards[6]`** | **P1** | Top 3 Bull + Top 3 Bear quick cards (`LTP`, `%`, `SUPPORT/RESISTANCE`) | Top 3 Bull + Top 3 Bear quick cards |
| 12 | **`event_risk_flag` & `catalyst_summary_12w`** | **P0** | NSE circulars/ASM + Indian RSS -> Local FinBERT + OpenRouter Tier 1 | RSS + CoinStats + NewsData -> Local FinBERT + OpenRouter Tier 1 |
| 13 | **`fno_ban_flag` & `mwpl_pct`** *(NSE)* | **P0** | Pre-open `08:45 IST` fetch of `nseindia.com/api/fo-secban` (`MWPL > 95%`) | N/A (replaced by exchange delisting/halt & wall veto) |
| 14 | **`lot_size`, `margin_req_inr`, `futures_basis_pct`** *(NSE)* | **P1** | Daily `08:30 IST` broker scrip master CSV + `(Fut - Cash) / Cash` | N/A (tick/step size & leverage tier) |
| 15 | **`funding_rate_pct`, `next_funding_ms`, `oi_usd`, `cost_bps`** *(Crypto)* | **P1** | N/A | Binance `@markPrice` + Bybit V5 `tickers` + `scalp_levels.py` |
| 16 | **`sector_or_narrative` & `segments[]`** | **P0** | Versioned `nse_fno_sectors.json` (215 stocks -> 21 NSE sectors) | CoinGecko Demo `/coins/categories` every 15m (`2,880 / 10,000` credits) |
| 17 | **`session_state`, `holiday_banner`, `replay_ts`** | **P1** | NSE Holiday/Muhurat JSON + 1m snapshots in `ob_snapshots_1m` | 24/7 UTC reset + rolling 24h 1m snapshots in `ob_snapshots_1m` |
| 18 | **`feed_health`, `llm_budget`, `cry002_flags`** | **P0** | `CRY-004` feed tracker + `llm_budget` + SEBI static IP status | Existing `CRY-004` + `llm_budget.py` + `CRY-002` dual-flag lock |

---

## 5. Core Quantitative Formulas (`ob-quant-core`)

1. **One-Directional Strength Score:**
   - `up_exc = max(0, session_high - open)`, `dn_exc = max(0, open - session_low)`.
   - If `ltp > open` and `dn_exc > 0` and `(up_exc / dn_exc) <= 2.0`: return `0.0` (`FLAT`, excluded from `ex-0` ranks).
   - Otherwise `strength = (ltp - open) / avg_daily_move_50d`.
2. **Closed 5m Order Block & Verified `R:R`:**
   - Bullish OB: last red 5m candle before a **close-only** Break of Structure (BoS) above prior 3-bar swing high, accompanied by an FVG (`c[i+2].low > c[i].high`) or `>= 1.0x` avg-body displacement.
   - Invalidated immediately if any subsequent closed 5m candle closes beyond the far edge (`close < ob_low` for bull; `close > ob_high` for bear).
   - Verified `R:R` benchmark fixtures:
     - **IREDA (Bull):** `Z=113.20, S1=112.70, R2=114.55` -> `(114.55 - 113.20) / (113.20 - 112.70) = 2.70` (`1:2.7`).
     - **FORTIS (Bear):** `Z=839.85, R1=844.40, S2=827.10` -> `(839.85 - 827.10) / (844.40 - 839.85) = 2.80` (`1:2.8`).
3. **4-State OI Build-Up:**
   - `Price > 0 & OI > 0` -> `LONG BUILD-UP`
   - `Price < 0 & OI > 0` -> `SHORT BUILD-UP`
   - `Price > 0 & OI < 0` -> `SHORT COVERING`
   - `Price < 0 & OI < 0` -> `LONG UNWINDING`

---

## 6. 3-Tier AI News & Sentiment Pipeline (<= 88 Remote RPD Total)

- **Why:** CryptoPanic free API is discontinued (Apr 2026) and Groq free-tier caps tighten to **10 RPM / 100 RPD org-wide** (Dec 14, 2026).
- **Tier 0 (0 RPD — Local Continuous):** Local `ProsusAI/finbert` (with VADER fallback) + Event-Risk regex scoring 100% of raw headlines (NSE circulars/ASM, Indian financial RSS, CoinDesk/Cointelegraph/The Block RSS, CoinStats free 20k/mo, NewsData.io 200/day).
- **Tier 1 (73 RPD — Batched Catalyst Synthesis):** Top 15 novel entity-matched headlines every **15m NSE** (25/day) & **30m Crypto** (48/day) routed via **OpenRouter `:free` fallback array** (1,000 RPD unlocked with one-time $10 credit).
- **Tier 2 (~15 RPD — Selective Macro Sentinel):** Groq `gpt-oss-20b/120b` fired **ONLY** when a symbol enters Top-3 OB Pick or high-conviction breakout.
- **429 Graceful Fallback:** If all remote LLMs throttle, Tier-0 local FinBERT continues scoring 100% of headlines uninterrupted and displays a `LOCAL-ONLY` badge on `/sentiment`.

---

## 7. Market Data Feeds & Compliance

- **Binance USD-M Futures WS (Mandatory URL Cutover):** Replace retired `wss://fstream.binance.com/stream` with:
  - `wss://fstream.binance.com/market/stream` (`200 x @kline_1m` + `200 x @markPrice`)
  - `wss://fstream.binance.com/public/stream` (`200 x @aggTrade` + `40 x @depth20@100ms`)
- **Bybit V5 Public Linear WS:** `wss://stream.bybit.com/v5/public/linear` (`tickers.{symbol}`) for 100ms live OI & funding.
- **NSE 430-Instrument Baseline (215 Cash + 215 Futures):**
  - **DhanHQ Data API (₹499/mo):** 5,000 inst/WS + **20-level depth on 50 symbols** (keep concurrent sockets `<= 4`).
  - **Upstox API v3 (₹0):** 2,000 Full inst + Market Info News API.
  - **Angel One SmartAPI (₹0):** Best headless TOTP failover (reconcile `09:15` open ticks via 1m REST).
- **SEBI Retail Algo Compliance:** Read-only market data & paper trading require no static IP. Any future live order execution must enforce static IP whitelisting, daily OAuth + 2FA reset, and `<= 10 OPS` throttling.

---

## 8. API, WebSocket & Database DDL Contracts

### Core Endpoints
- `WS /ws/flow` (`permessage-deflate`, `<= 300 kbps/tab`): `tick_delta` every `500ms`, `footprint_batch` (Top 40 x 22 bins) every `2000ms`, event-driven `catalyst_push`.
- `GET /api/v1/meta`, `GET /api/v1/flow/snapshot`, `GET /api/v1/flow/replay?ts={iso}`, `GET /api/v1/ob/{symbol}`, `GET /api/v1/rrg`.
- `GET /api/v1/sentiment/{wire|catalysts|budget}`, `GET /api/v1/paper/book`, `GET/POST /api/v1/journal/*`, `GET /api/v1/audit/scoreboard`, `GET /api/v1/system/health` (Bearer).
- **Preserved Jarvis Seam:** `GET /integration/v1/summary` (`TRD-002` loopback, additive `top_ob_picks` & `event_risk_alerts` only).

### Unified SQLite / PostgreSQL Migrations
```sql
CREATE TABLE IF NOT EXISTS ob_baselines_50d (
    market_mode VARCHAR(10) NOT NULL, symbol VARCHAR(32) NOT NULL, session_date DATE NOT NULL,
    group_name VARCHAR(48) NOT NULL, avg_daily_move_50d DOUBLE PRECISION NOT NULL,
    corp_action_adjusted BOOLEAN NOT NULL DEFAULT TRUE, prior_day_oi DOUBLE PRECISION DEFAULT 0,
    pdh DOUBLE PRECISION, pdl DOUBLE PRECISION, pdc DOUBLE PRECISION,
    lot_size INTEGER DEFAULT 1, mwpl_pct DOUBLE PRECISION DEFAULT 0, fno_ban_flag BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (market_mode, symbol, session_date)
);

CREATE TABLE IF NOT EXISTS ob_zones (
    zone_id VARCHAR(64) PRIMARY KEY, market_mode VARCHAR(10) NOT NULL, symbol VARCHAR(32) NOT NULL,
    session_date DATE NOT NULL, side VARCHAR(4) NOT NULL, ob_low DOUBLE PRECISION NOT NULL,
    ob_high DOUBLE PRECISION NOT NULL, zone_z DOUBLE PRECISION NOT NULL, stop_price DOUBLE PRECISION NOT NULL,
    target_1 DOUBLE PRECISION NOT NULL, target_2 DOUBLE PRECISION NOT NULL, rr_ratio DOUBLE PRECISION NOT NULL,
    bos_price DOUBLE PRECISION NOT NULL, has_fvg BOOLEAN NOT NULL DEFAULT FALSE,
    status VARCHAR(16) NOT NULL DEFAULT 'ACTIVE', formed_ts BIGINT NOT NULL, invalidated_ts BIGINT
);

CREATE TABLE IF NOT EXISTS ob_snapshots_1m (
    market_mode VARCHAR(10) NOT NULL, snapshot_ts BIGINT NOT NULL,
    bullish_count INTEGER NOT NULL, bearish_count INTEGER NOT NULL, choppy_zero_count INTEGER NOT NULL,
    payload_json TEXT NOT NULL, PRIMARY KEY (market_mode, snapshot_ts)
);

CREATE TABLE IF NOT EXISTS market_catalysts (
    catalyst_id VARCHAR(64) PRIMARY KEY, market_mode VARCHAR(10) NOT NULL, tier SMALLINT NOT NULL,
    symbol VARCHAR(32) NOT NULL, group_name VARCHAR(48), catalyst_type VARCHAR(32) NOT NULL,
    sentiment_score DOUBLE PRECISION NOT NULL, event_risk_flag BOOLEAN NOT NULL DEFAULT FALSE,
    event_risk_reason VARCHAR(160), summary_12w VARCHAR(200) NOT NULL, macro_verdict VARCHAR(16) DEFAULT 'NOT_EVALUATED',
    source_name VARCHAR(64) NOT NULL, url_hash VARCHAR(64) NOT NULL, published_ts BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS journal_entries (
    entry_id VARCHAR(64) PRIMARY KEY, market_mode VARCHAR(10) NOT NULL, trade_id VARCHAR(64),
    symbol VARCHAR(32) NOT NULL, side VARCHAR(8) NOT NULL, setup_tag VARCHAR(32) NOT NULL,
    from_date DATE NOT NULL, to_date DATE, entry_price DOUBLE PRECISION NOT NULL, exit_price DOUBLE PRECISION,
    qty DOUBLE PRECISION NOT NULL, fees_and_funding DOUBLE PRECISION NOT NULL DEFAULT 0,
    net_pnl DOUBLE PRECISION NOT NULL DEFAULT 0, notes TEXT
);
```

---

## 9. Phased Execution Checklist for Cursor

- **Phase 0 (Day 1):** Inspect both local repos, generate `ROUTE_INVENTORY.md`, clean up duplicate PR `#52`/`#53` (`CRY-004`), verify baseline `make check`.
- **Phase 1 (Days 2–4):** Implement 3-Tier AI Sentiment (`<=88 RPD`), migrate Binance WS URLs, add Bybit V5 OI WS + CoinGecko categories, wire NSE 430-inst WS + 20-depth + F&O Ban + Circulars, run SQL migrations.
- **Phase 2 (Days 5–8):** Build shared `ob-quant-core` (Strength, 5m OB, S1–S4/R1–R4, 22-bin footprint, OI Build-Up, `Δ` vs VWAP, Pick Gates, `CONV`, 1m replay snapshots) with deterministic offline unit tests (IREDA `1:2.7`, FORTIS `1:2.8`).
- **Phase 3 (Days 9–14):** Build multiplexed `WS /ws/flow` + REST `/api/v1/*` + shared `ob-terminal-ui` (Primary Order-Block.com Page 1 + Candlestick OB Popover + Bookmap Tab 2 + RRG Toggle + Pages 2–5).
- **Phase 4 & 5 (Days 15–20):** Redirect deprecated legacy routes, verify `TRD-002` Jarvis sync & `CRY-002` paper locks, run 215-ticker replay soak test (`>=55 FPS`, `<150 MB` heap, `<300 kbps` WS), deploy.