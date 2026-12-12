from __future__ import annotations

import re

import structlog

from config.settings import settings

log = structlog.get_logger()

# Financial & Geopolitical high-impact keyword modifiers
_BULLISH_KEYWORDS = {
    "surge": 0.4, "rally": 0.4, "bullish": 0.5, "approved": 0.6, "approval": 0.6,
    "etf": 0.3, "inflow": 0.4, "partnership": 0.3, "adoption": 0.4, "breakout": 0.4,
    "all-time high": 0.5, "ath": 0.5, "upgrade": 0.3, "cut": 0.3, "easing": 0.3,
    "expansion": 0.3, "buy": 0.3, "staking": 0.2, "integration": 0.3,
    "rate cut": 0.4, "dovish": 0.4, "etf inflow": 0.5, "institutional": 0.3,
    "accumulation": 0.3, "short squeeze": 0.4, "treasury": 0.2,
}

_BEARISH_KEYWORDS = {
    "crash": -0.6, "dump": -0.5, "bearish": -0.5, "hack": -0.7, "exploit": -0.7,
    "lawsuit": -0.5, "sec": -0.3, "ban": -0.6, "liquidation": -0.5, "outflow": -0.4,
    "fraud": -0.7, "investigation": -0.4, "scam": -0.6, "insolvent": -0.8,
    "war": -0.5, "escalation": -0.4, "sanction": -0.4, "hike": -0.3, "inflation": -0.3,
    "rate hike": -0.4, "hawkish": -0.4, "etf outflow": -0.5, "tariff": -0.4,
    "default": -0.5, "liquidation cascade": -0.6, "depeg": -0.7, "bankrupt": -0.7,
}


class SentimentAnalyzer:
    """
    Analyzes news headlines with a lightweight bullish/bearish keyword lexicon —
    self-contained, no corpus download needed, cloud-safe on Render's free
    512MB tier. Set USE_FINBERT=true to use the (much heavier, ~440MB RAM)
    FinBERT transformer pipeline instead.
    """

    def __init__(self) -> None:
        self._mode = "lexicon"
        self._pipe = None

        if settings.use_finbert:
            try:
                from transformers import pipeline
                log.info("loading_finbert_pipeline")
                self._pipe = pipeline("text-classification", model="ProsusAI/finbert")
                self._mode = "finbert"
                log.info("finbert_loaded_successfully")
            except Exception as exc:
                log.warning("finbert_load_failed_falling_back_to_lexicon", error=str(exc))
                self._mode = "lexicon"

    def score(self, headlines: list[str]) -> float:
        """
        Calculates aggregate sentiment from -1.0 (strongly bearish) to +1.0 (strongly bullish).
        """
        if not headlines:
            return 0.0

        if self._mode == "finbert" and self._pipe:
            try:
                results = self._pipe(headlines, truncation=True, max_length=512)
                scores: list[float] = []
                for r in results:
                    lbl = r.get("label", "").lower()
                    conf = float(r.get("score", 0.0))
                    if lbl == "positive":
                        scores.append(conf)
                    elif lbl == "negative":
                        scores.append(-conf)
                    else:
                        scores.append(0.0)
                return round(sum(scores) / len(scores), 3)
            except Exception as exc:
                log.warning("finbert_inference_failed", error=str(exc))

        scores = [self._score_single_text(text) for text in headlines]
        return round(sum(scores) / len(scores), 3) if scores else 0.0

    def _score_single_text(self, text: str) -> float:
        text_lower = text.lower()
        keyword_delta = 0.0

        for kw, delta in _BULLISH_KEYWORDS.items():
            if re.search(rf"\b{re.escape(kw)}\b", text_lower):
                keyword_delta += delta

        for kw, delta in _BEARISH_KEYWORDS.items():
            if re.search(rf"\b{re.escape(kw)}\b", text_lower):
                keyword_delta += delta

        return max(-1.0, min(1.0, keyword_delta))
