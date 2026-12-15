"""
One way to ask a model something, across four providers.

Why a layer at all
------------------
Groq was hardcoded into the sentinel: its endpoint, its auth header, its
model-not-found retry. That was fine while Groq was the only account. It
stops being fine for two reasons, and neither is about wanting variety.

The first is that the pre-trade review sits in the signal path. When Groq
rate-limits — and a free tier does, usually at the worst moment — the review
returns nothing, the signal fires unreviewed, and the log line for that is a
debug-level exception nobody reads. A second provider behind the first turns
an outage into a slower answer instead of a silently missing one.

The second is that these calls are not one job. A pre-trade check has to come
back before the price moves, so it wants the fastest model that can follow
instructions. A post-mortem on a closed trade has no deadline at all and is
building a dataset worth keeping, so it wants the best reasoning available. A
weekly pass over aggregated statistics wants the strongest model there is and
runs four times a month. Pointing all three at one model gets at most one of
them right.

Roles, not providers
--------------------
Callers ask for a ROLE — "pre_trade", "post_trade", "research" — and the
chain behind that role is configuration. Nothing in the trading code names a
vendor, so changing where post-mortems run is an env var rather than a patch.

Provenance is recorded
----------------------
Every reply carries which provider and model actually served it. Post-mortems
accumulate into a labelled dataset, and a dataset whose rows were written by
three different models with no way to tell which is a dataset you cannot
later trust. `served_by` is not diagnostics; it is a column.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import structlog

from config.settings import settings

log = structlog.get_logger()

# Groq, OpenRouter and Google AI Studio all expose an OpenAI-shaped
# /chat/completions, so one adapter covers three of the four. Anthropic has
# its own request shape and its own SDK, which is the fourth.
OPENAI_SHAPED = "openai"
ANTHROPIC_SHAPED = "anthropic"


def should_call_again(elapsed_ratio: float, min_elapsed_ratio: float,
                      current_value: float, last_value: float,
                      min_delta: float) -> bool:
    """
    Is it worth spending another AI call on this?

    Extracted from mirror-review's re-review gate (analysis/mirror_review.py
    / scheduler/runner.py::_mirror_review_job), which fires a second AI call
    on a tracked candidate only once enough of its own budgeted window has
    passed AND a cheap local re-score has moved enough to be worth a second
    opinion. Both conditions are cheap and local — no AI, no I/O — which is
    what makes them worth checking before ever reaching for a call.

    `elapsed_ratio` / `min_elapsed_ratio` is deliberately a ratio rather than
    a fixed "seconds since last call": mirror-review's own window is a
    fraction of the SIGNAL's timeframe (20 minutes of a 1h signal, say), not
    a role-wide cadence, and different roles measure "enough time" in
    different units. A caller that wants a plain wall-clock gap passes
    elapsed_seconds / min_gap_seconds for both ratio arguments instead — the
    function only ever compares a ratio to 1.0, so either usage is exact.

    Pure and side-effect free, same as its callers demand: this only answers
    "should", never itself places the call.
    """
    moved = abs(current_value - last_value) >= min_delta
    return elapsed_ratio >= min_elapsed_ratio and moved


# Per-role daily AI call counter. Rolls over at UTC midnight rather than a
# rolling 24h window — the same simplification event_monitor's own daily cap
# (settings.event_monitor_daily_cap, scheduler/runner.py's _monitor_calls)
# already makes, so this follows an existing pattern instead of inventing a
# second one. In-process only: a redeploy resets it, which is fine for a
# "is something runaway right now" dashboard number, not a billing ledger.
_calls_today: dict[str, int] = {}
_calls_today_date: date | None = None


def _record_call(role: str) -> None:
    global _calls_today_date
    today = datetime.now(UTC).date()
    if _calls_today_date != today:
        _calls_today.clear()
        _calls_today_date = today
    _calls_today[role] = _calls_today.get(role, 0) + 1


def calls_today() -> dict[str, int]:
    """{role: count} of ask_json() calls made since the last UTC midnight.

    Every AI call in this codebase funnels through ask_json(), so this covers
    every role automatically — surfaced on /api/debug/perf so a runaway
    feature (a role suddenly calling far more than the others) is visible
    without reading logs.
    """
    today = datetime.now(UTC).date()
    if _calls_today_date != today:
        return {}
    return dict(_calls_today)


_circuit_breakers: dict[str, datetime] = {}  # target -> active_until_utc


def trip_circuit_breaker(target: str, seconds: int = 45, reason: str = "") -> None:
    """Pause a provider or specific model for some seconds when hitting rate limits or repeated errors."""
    until = datetime.now(UTC) + timedelta(seconds=seconds)
    _circuit_breakers[target] = until
    log.warning("llm_circuit_breaker_tripped", target=target, pause_seconds=seconds,
                until=until.isoformat(), reason=reason[:120])


def is_circuit_open(provider_name: str, model: str = "") -> bool:
    """Return True if this provider or specific model is currently paused in a circuit breaker cooldown."""
    keys = [provider_name]
    if model:
        keys.insert(0, f"{provider_name}/{model}")
    for key in keys:
        until = _circuit_breakers.get(key)
        if not until:
            continue
        if datetime.now(UTC) >= until:
            del _circuit_breakers[key]
            log.info("llm_circuit_breaker_reset", target=key)
        else:
            return True
    return False


@dataclass(frozen=True)
class Provider:
    name: str
    kind: str
    endpoint: str
    key_attr: str
    # A provider whose address is configuration rather than a constant: a
    # self-hosted model lives wherever its owner put it, and that address is
    # also the switch. Empty means "not set up", so the chain skips it.
    endpoint_attr: str = ""
    # A model running on your own machine has nothing to authenticate to.
    needs_key: bool = True

    @property
    def api_key(self) -> str:
        raw = getattr(settings, self.key_attr, None)
        if raw is None:
            return ""
        return raw.get_secret_value() if hasattr(raw, "get_secret_value") else str(raw)

    @property
    def url(self) -> str:
        if not self.endpoint_attr:
            return self.endpoint
        base = (getattr(settings, self.endpoint_attr, "") or "").strip().rstrip("/")
        return f"{base}{self.endpoint}" if base else ""

    @property
    def configured(self) -> bool:
        if self.name == "hf":
            return bool(self.api_key) or bool(self.url)
        return bool(self.api_key) if self.needs_key else bool(self.url)


PROVIDERS: dict[str, Provider] = {
    "groq": Provider(
        "groq", OPENAI_SHAPED,
        "https://api.groq.com/openai/v1/chat/completions", "groq_api_key"),
    "openrouter": Provider(
        "openrouter", OPENAI_SHAPED,
        "https://openrouter.ai/api/v1/chat/completions", "openrouter_api_key"),
    "gemini": Provider(
        "gemini", OPENAI_SHAPED,
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "gemini_api_key"),
    "anthropic": Provider(
        "anthropic", ANTHROPIC_SHAPED,
        "https://api.anthropic.com/v1/messages", "anthropic_api_key"),
    # A model on hardware you own. Ollama serves an OpenAI-shaped
    # /v1/chat/completions, so it needs no adapter of its own — only an
    # address and permission to have no key.
    "ollama": Provider(
        "ollama", OPENAI_SHAPED, "/v1/chat/completions", "",
        endpoint_attr="ollama_base_url", needs_key=False),
    # Hugging Face: serverless inference API or custom space endpoint.
    # Supported natively via huggingface_hub AsyncInferenceClient with DDGS web search.
    "hf": Provider(
        "hf", OPENAI_SHAPED, "/v1/chat/completions", "hf_api_token",
        endpoint_attr="hf_base_url", needs_key=True),
}


@dataclass
class Reply:
    """What came back, and who answered. Empty `data` means nobody did."""

    data: dict[str, Any] = field(default_factory=dict)
    provider: str = ""
    model: str = ""
    latency_ms: int = 0
    attempts: list[str] = field(default_factory=list)
    # "provider/model: why" for each link that did not answer, so a page can
    # say why the web-search model was skipped without anyone reading logs.
    failures: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.data)

    @property
    def served_by(self) -> str:
        return f"{self.provider}/{self.model}" if self.provider else ""


def _parse_chain(raw: str) -> list[tuple[str, str]]:
    """
    "groq:llama-3.3-70b, openrouter:qwen/qwen3-32b" -> [(provider, model), ...]

    A string rather than structured config because it lives in an env var and
    the whole point is changing it without a deploy. Entries naming an unknown
    provider are dropped with a warning rather than raising: a typo in one
    fallback should not take down the primary.
    """
    chain: list[tuple[str, str]] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        provider, _, model = part.partition(":")
        provider, model = provider.strip().lower(), model.strip()
        if provider not in PROVIDERS:
            log.warning("llm_unknown_provider", provider=provider, entry=part)
            continue
        if not model:
            log.warning("llm_entry_has_no_model", entry=part)
            continue
        chain.append((provider, model))
    return chain


def chain_for(role: str) -> list[tuple[str, str]]:
    """The configured chain for a role, minus providers with no key set."""
    raw = getattr(settings, f"llm_chain_{role}", "") or ""
    full = _parse_chain(raw)
    usable = [(p, m) for p, m in full if PROVIDERS[p].configured]
    if full and not usable:
        log.warning("llm_no_configured_provider_for_role", role=role,
                    wanted=[p for p, _ in full])
    return usable


def _extract_json(text: str) -> dict[str, Any]:
    """
    Pull an object out of a reply.

    Models asked for JSON mostly return JSON, and sometimes return JSON inside
    a ```json fence or after a sentence of preamble. Not every provider
    supports a response_format that forbids that, so the slicing fallback is
    load-bearing rather than defensive.
    """
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```")[1] if "```" in text[3:] else text[3:]
        if text.startswith("json"):
            text = text[4:]
    try:
        parsed = json.loads(text)
        # Callers index the reply as a dict; a bare list or number from a
        # confused model must read as "no answer", not raise downstream.
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        start, end = text.find("{"), text.rfind("}")
        if 0 <= start < end:
            try:
                parsed = json.loads(text[start:end + 1])
                return parsed if isinstance(parsed, dict) else {}
            except Exception:
                return {}
        return {}


async def _call_openai_shaped(provider: Provider, model: str, system: str,
                              user: str, max_tokens: int, temperature: float,
                              timeout: float) -> str:
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    # Gemini's compatibility endpoint rejects response_format; Groq and
    # OpenRouter accept it and it measurably reduces prose around the object.
    # "openai/gpt-oss-120b+search" turns on Groq's built-in browser_search
    # tool, the replacement for the decommissioned groq/compound. Tools and
    # json_object do not mix, so a searching call relies on _extract_json.
    search = model.endswith("+search")
    if search:
        model = model[:-len("+search")]
        payload["model"] = model
        if provider.name == "groq":
            payload["tools"] = [{"type": "browser_search"}]
        else:
            # No built-in search here: fetch DuckDuckGo results on this server and put them in the prompt,
            # as _call_hf does, so a search role still has a free fallback when Groq's daily quota is spent.
            # Fresh context without Groq's token-hungry browser tool (18 Oct 2026: ~10-36k tokens per call spent
            # Groq's free daily quota by evening): our own feeds' latest headlines, plus web snippets when DDG answers
            heads = await _fresh_headlines_block()
            snippets = await asyncio.to_thread(_search_ddg, _derive_search_query(user), 5)
            blocks = []
            if heads:
                blocks.append(f"Latest headlines from our news feeds (newest first, UTC):\n{heads}")
            if snippets:
                blocks.append(f"Real-time web search results (retrieved just now):\n{snippets}")
            if blocks:
                payload["messages"][0]["content"] = (
                    f"{system}\n\n" + "\n\n".join(blocks) + "\n\nGround your answer in these items only; "
                    "never report a result for something dated after the current time. Output valid JSON only.")
            search = False                      # json_object mode is fine without tools
    if provider.name != "gemini" and not search:
        payload["response_format"] = {"type": "json_object"}
    # Reasoning models spend max_tokens on thinking before they write the
    # answer, so a 120-token budget comes back empty and the chain falls
    # through silently. qwen3 on Ollama thinks unless told not to ("none"
    # maps to think:false on /v1); gpt-oss on Groq is kept to "low".
    if provider.name == "ollama":
        payload["reasoning_effort"] = "none"
    elif provider.name == "groq" and model.startswith("openai/gpt-oss"):
        payload["reasoning_effort"] = "low"

    headers = {"Content-Type": "application/json"}
    if provider.needs_key or provider.api_key:
        headers["Authorization"] = f"Bearer {provider.api_key}"
    if provider.name == "openrouter":
        # OpenRouter asks callers to identify themselves; without these the
        # request works but is rate-limited more aggressively.
        headers["HTTP-Referer"] = "https://github.com/dhruvparekhdp/crypto-signal-engine"
        headers["X-Title"] = "crypto-signal-engine"

    if search:
        system = (system + "\nNote: Do not call custom functions or tools named 'json'. "
                           "Only use browser_search if needed for news research, and write your "
                           "final output as plain text containing a valid JSON object.")
        payload["messages"] = [{"role": "system", "content": system},
                                {"role": "user", "content": user}]

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(provider.url, json=payload, headers=headers)
        if resp.status_code == 400 and search and "tool" in resp.text.lower():
            # Groq search tool error fallback: retry without tool attachment
            log.warning("groq_search_tool_error_fallback", error=resp.text[:120])
            payload.pop("tools", None)
            payload["response_format"] = {"type": "json_object"}
            resp = await client.post(provider.url, json=payload, headers=headers)
        from collectors.llm_budget import budget
        resp_headers = getattr(resp, "headers", None) or {}
        if resp.status_code == 429:
            wait = budget().cooldown_from_error(provider.name, model, resp.text, resp_headers.get("retry-after"))
            raise RuntimeError(f"{provider.name} returned 429 (cooling down {wait / 60:.0f} min): {resp.text[:160]}")
        if resp.status_code == 404 and provider.name == "openrouter":
            # "This model is unavailable for free" / "No endpoints found": retrying every few minutes only adds noise
            budget().bench(provider.name, model, 6 * 3600, resp.text)
        if resp.status_code != 200:
            raise RuntimeError(f"{provider.name} returned {resp.status_code}: {resp.text[:200]}")
        body = resp.json()
        used = (body.get("usage") or {}).get("total_tokens") or (len(system) + len(user)) // 4 + max_tokens
        budget().observe(provider.name, model, used, resp_headers)
        choices = body.get("choices", [])
        if not choices:
            return ""
        return choices[0]["message"].get("content", "") or ""


async def _call_anthropic(model: str, system: str, user: str,
                          max_tokens: int, timeout: float) -> str:
    from anthropic import AsyncAnthropic

    client = AsyncAnthropic(api_key=PROVIDERS["anthropic"].api_key, timeout=timeout)
    message = await client.messages.create(
        model=model,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    return "".join(b.text for b in message.content if b.type == "text")


_HEADS_CACHE: dict = {"t": 0.0, "v": ""}


def format_headlines(rows) -> str:
    """One line per headline with its own time in UTC and IST, so a model quoting a time never has to convert
    (18 Oct 2026: a briefing stamped every event with the current time instead)."""
    from datetime import timedelta
    return "\n".join(f"- {r.published_at:%m-%d %H:%M} UTC ({r.published_at + timedelta(hours=5, minutes=30):%H:%M} IST) "
                     f"[{(r.source or '').split(':')[0]}] {r.headline}" for r in rows)


async def _fresh_headlines_block(hours: int = 8, limit: int = 40) -> str:
    """Our RSS feeds' newest scored headlines (not AI briefing rows, not noise, not future-dated), cached 60 s."""
    if time.time() - _HEADS_CACHE["t"] < 60:
        return _HEADS_CACHE["v"]
    text = ""
    try:
        from datetime import UTC, datetime, timedelta

        from storage.database import AsyncSessionFactory
        from storage.repository import Repository
        async with AsyncSessionFactory() as session:
            rows = await Repository(session).news_sentiment_since(hours)
        now = datetime.now(UTC).replace(tzinfo=None)
        keep = [r for r in rows if r.headline and r.published_at and r.published_at <= now + timedelta(minutes=15)
                and not (r.source or "").startswith("web_briefing") and r.event_type != "noise"][:limit]
        text = format_headlines(keep)
    except Exception:  # noqa: BLE001 - no database (tests, scripts): web snippets only
        text = ""
    _HEADS_CACHE.update(t=time.time(), v=text)
    return text


def _search_ddg(query: str, max_results: int = 5) -> str:
    """Run a real-time web search on EC2 via DuckDuckGo."""
    try:
        try:
            from ddgs import DDGS
        except ImportError:
            from duckduckgo_search import DDGS
        with DDGS() as ddgs:
            results = list(ddgs.text(query, max_results=max_results))
        if not results:
            return ""
        snippets = []
        for r in results:
            title = (r.get("title") or "").strip()
            body = (r.get("body") or "").strip()
            if title and body:
                snippets.append(f"- {title}: {body}")
        return "\n".join(snippets)
    except Exception as exc:
        log.warning("hf_search_ddg_failed", query=query[:60], error=str(exc))
        return ""


def _derive_search_query(user: str) -> str:
    """Extract a clean, targeted query for DuckDuckGo from the prompt text."""
    lowered = user.lower()
    if "briefing" in lowered or "brief me" in lowered:
        return "crypto market news bitcoin ethereum macro economy today"
    if "attribution" in lowered or "why" in lowered or "%" in user:
        return "crypto market movers bitcoin altcoins news why market moving today"
    words = [w for w in user.split() if "{" not in w and "}" not in w and len(w) < 20]
    clean = " ".join(words[:15])
    return f"crypto news {clean}" if clean else "crypto market news today"


async def _call_hf(model: str, system: str, user: str, max_tokens: int,
                   temperature: float, timeout: float) -> str:
    """
    Call Hugging Face via serverless router or custom space endpoint.
    If the model ends in +search or :online, performs real-time DuckDuckGo
    search on EC2 and injects fresh snippets into the prompt.
    """
    search = model.endswith("+search") or model.endswith(":online")
    if model.endswith("+search"):
        model = model[:-len("+search")]
    elif model.endswith(":online"):
        model = model[:-len(":online")]

    original_model = model
    if model in ("analyst", "default", ""):
        model = "meta-llama/Llama-3.3-70B-Instruct"

    if search:
        query = _derive_search_query(user)
        snippets = await asyncio.to_thread(_search_ddg, query, 5)
        if snippets:
            system = (
                f"{system}\n\n"
                f"Real-time web search results (retrieved just now for context):\n"
                f"{snippets}\n\n"
                "Use the factual findings above from recent news to ground your response. "
                "Output valid JSON only."
            )

    token = PROVIDERS["hf"].api_key
    base_url = (getattr(settings, "hf_base_url", "") or "").strip().rstrip("/") or None
    if model == "meta-llama/Llama-3.3-70B-Instruct" and original_model in ("analyst", "default", "") and not base_url:
        # "analyst" means our own Space; without one it would fall through to paid serverless inference
        raise RuntimeError("hf: no Space configured (hf_base_url is empty)")
    if base_url:
        # Our own Space (huggingface_space/): the model name it expects, JSON mode, and the time a Space call needs.
        # Auth: the Space's own key if one is set, else the saved HF token (what a private Space requires).
        space_key = getattr(settings, "hf_space_api_key", None)
        key = space_key.get_secret_value() if space_key is not None else token
        url = f"{base_url}/v1/chat/completions"
        headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {key}"} if key else {})}
        payload = {"model": original_model or "analyst", "temperature": temperature, "max_tokens": max_tokens,
                   "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                   "response_format": {"type": "json_object"}}
        async with httpx.AsyncClient(timeout=max(timeout, settings.hf_space_timeout_seconds)) as client:
            resp = await client.post(url, json=payload, headers=headers)
        from collectors.llm_budget import budget
        if resp.status_code != 200:
            raise RuntimeError(f"hf space returned {resp.status_code}: {resp.text[:200]}")
        budget().observe("hf", original_model or "analyst", (resp.json().get("usage") or {}).get("total_tokens") or 0)
        choices = resp.json().get("choices", [])
        return choices[0]["message"].get("content", "") if choices else ""

    try:
        from huggingface_hub import AsyncInferenceClient

        client = AsyncInferenceClient(
            token=token or None,
            base_url=base_url,
            timeout=timeout,
        )
        resp = await client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            max_tokens=max_tokens,
            temperature=temperature,
        )
        if resp.choices:
            return resp.choices[0].message.content or ""
        return ""
    except ImportError:
        endpoint = base_url or "https://router.huggingface.co"
        url = f"{endpoint}/v1/chat/completions"
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        payload = {
            "model": model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, json=payload, headers=headers)
            if resp.status_code != 200:
                raise RuntimeError(f"hf returned {resp.status_code}: {resp.text[:200]}")
            choices = resp.json().get("choices", [])
            return choices[0]["message"].get("content", "") if choices else ""


def _log_call(role: str, system: str, user: str, text: str, provider: str, model: str, ms: int) -> None:
    """Keep every successful AI call (prompt and answer) as future fine-tuning data: data/llm_calls/YYYY-MM-DD.jsonl.
    Prompts carry market data and headlines, never keys. Failures to write are ignored."""
    if not getattr(settings, "llm_call_log", False):
        return
    try:
        import json as _json
        from pathlib import Path
        d = Path("data/llm_calls")
        d.mkdir(parents=True, exist_ok=True)
        rec = {"ts": datetime.now(UTC).isoformat(), "role": role, "provider": provider, "model": model, "ms": ms,
               "ok": True, "system": system, "user": user, "response": text}
        with open(d / f"{datetime.now(UTC):%Y-%m-%d}.jsonl", "a") as f:
            f.write(_json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


async def ask_json(role: str, system: str, user: str, *, max_tokens: int = 512,
                   temperature: float = 0.2, timeout: float = 20.0) -> Reply:
    """
    Ask the chain for this role until one answers with a JSON object.

    Never raises. Every caller is on a path where the trade has already been
    decided or already closed, and an unavailable reviewer must cost the
    review and nothing else. A caller that cannot tell "the model said
    nothing" from "the model was unreachable" gets the same empty Reply for
    both, which is correct: neither is an opinion.

    A provider that answers with something that is not an object counts as a
    failure and the chain moves on — an empty dict from a reachable provider
    is indistinguishable downstream from an outage, so it should not end the
    search.
    """
    from collectors import ai_ledger
    started = time.perf_counter()
    attempts: list[str] = []
    failures: list[str] = []
    _record_call(role)

    for provider_name, model in chain_for(role):
        attempts.append(f"{provider_name}/{model}")
        if is_circuit_open(provider_name, model):
            failures.append(f"{provider_name}/{model}: circuit breaker open (paused)")
            ai_ledger.note(role, "circuit_open", provider_name, model)
            continue

        if provider_name == "hf" and model.removesuffix("+search") in ("analyst", "default") \
                and not (getattr(settings, "hf_base_url", "") or "").strip():
            continue                                      # our Space is not set up yet: nothing to try, nothing to log
        from collectors.llm_budget import budget
        est = (len(system) + len(user)) // 4 + max_tokens + (4000 if model.endswith("+search") and provider_name == "groq" else 0)
        ok, wait, why = budget().allow(provider_name, model, est)
        if not ok and wait <= 8:
            await asyncio.sleep(wait)                     # a few seconds of per-minute budget: worth waiting
            ok, wait, why = budget().allow(provider_name, model, est)
        if not ok:
            log.info("llm_budget_skip", role=role, provider=provider_name, model=model, reason=why, ok_in_s=round(wait))
            failures.append(f"{provider_name}/{model}: skipped, {why}; ok again in {wait / 60:.0f} min")
            ai_ledger.note(role, "budget_skip", provider_name, model, detail=why)
            continue

        if len(attempts) > 1:
            # Pacing gap: at least 1.0 second delay between 1st and 2nd API attempts
            await asyncio.sleep(1.0)

        provider = PROVIDERS[provider_name]
        try:
            if provider.kind == ANTHROPIC_SHAPED:
                text = await _call_anthropic(model, system, user, max_tokens, timeout)
            elif provider_name == "hf":
                text = await _call_hf(model, system, user, max_tokens, temperature, timeout)
            else:
                text = await _call_openai_shaped(
                    provider, model, system, user, max_tokens, temperature, timeout)

            data = _extract_json(text)
            if not data:
                log.warning("llm_reply_was_not_json", role=role,
                            provider=provider_name, model=model, head=text[:120])
                failures.append(f"{provider_name}/{model}: reply was not JSON "
                                f"({text.strip()[:80]!r})")
                ai_ledger.note(role, "not_json", provider_name, model, detail=text.strip()[:80])
                continue

            elapsed = int((time.perf_counter() - started) * 1000)
            _log_call(role, system, user, text, provider_name, model, elapsed)
            ai_ledger.note(role, "ok", provider_name, model, elapsed,
                           detail=f"fallback after {len(attempts) - 1}" if len(attempts) > 1 else "")
            if len(attempts) > 1:
                log.info("llm_served_by_fallback", role=role,
                         served_by=f"{provider_name}/{model}", after=attempts[:-1])
            return Reply(data=data, provider=provider_name, model=model,
                         latency_ms=elapsed, attempts=attempts, failures=failures)

        except Exception as exc:
            err_str = str(exc).lower()
            if any(k in err_str for k in ("429", "rate limit", "quota", "too many requests", "resource_exhausted")):
                from collectors.llm_budget import budget
                if "cooling down" not in err_str:          # openai-shaped calls already set it from the reply
                    budget().cooldown_from_error(provider_name, model, str(exc))
            elif any(k in err_str for k in ("503", "service unavailable", "bad gateway")):
                trip_circuit_breaker(f"{provider_name}/{model}", seconds=30, reason=str(exc))
            log.warning("llm_provider_failed", role=role, provider=provider_name,
                        model=model, error=str(exc)[:200])
            failures.append(f"{provider_name}/{model}: {str(exc)[:160] or type(exc).__name__}")
            ai_ledger.note(role, "error", provider_name, model, detail=str(exc)[:160] or type(exc).__name__)

    log.warning("llm_no_provider_answered", role=role, attempts=attempts)
    ai_ledger.note(role, "no_answer", ms=int((time.perf_counter() - started) * 1000),
                   detail=f"{len(attempts)} tried")
    return Reply(latency_ms=int((time.perf_counter() - started) * 1000),
                 attempts=attempts, failures=failures)
