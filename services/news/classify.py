"""Read a news item with Claude: is it about the stock/commodity, how material is it, which way does it point?

Used by the stock news watcher and the commodity tracker to decide which items are worth a Telegram alert.
Optional: it switches on only when the `anthropic` package is installed and credentials are available
(ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN or an `ant auth login` profile). Without it, the watchers fall back
to sending only high-priority exchange filings.

The reading describes the news; it is not a trading recommendation.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path

MODEL = "claude-opus-5-5"
SCHEMA = {
    "type": "object",
    "properties": {
        "relevant": {"type": "boolean"},
        "materiality": {"type": "string", "enum": ["high", "medium", "low"]},
        "direction": {"type": "string", "enum": ["positive", "negative", "mixed", "unclear"]},
        "reason": {"type": "string"},
    },
    "required": ["relevant", "materiality", "direction", "reason"],
    "additionalProperties": False,
}
SYSTEM = """You read Indian market news for an alert system. For each item you get the subject (an NSE-listed company or an MCX commodity), the source, the headline and any filing or article text.

Decide:
- relevant: true only if the item is specifically about the subject (not a market wrap, list of stocks, or passing mention).
- materiality: how likely the item is to move the subject's price in the next few days.
  high: quarterly results with figures or clear beats/misses, guidance changes, large orders or contract wins relative to the company's size, mergers, acquisitions, stake sales, open offers, fund raising at a discount, regulatory or legal actions (bans, penalties, raids, fraud, licence cancellations), credit rating changes, management exits, default or insolvency; for commodities, supply shocks (OPEC decisions, wars, sanctions, outages), central-bank rate decisions, inventory surprises.
  medium: news that can matter but is incremental or already expected.
  low: routine compliance (board meeting notices, trading-window closures, newspaper ads, share-certificate losses, AGM paperwork), price-commentary articles that only describe a move, generic outlook pieces.
- direction: the item's likely effect on the subject's price - positive, negative, mixed (clear effects both ways), or unclear (the text does not say enough, e.g. results filed without figures, or a move explained only as "investors reacted").
- reason: one short sentence (at most 25 words) saying what in the text drives your reading. Quote the key fact or number if there is one.

Judge only from the text given. Do not guess figures that are not stated. Do not give trading advice."""


@dataclass
class Reading:
    relevant: bool
    materiality: str
    direction: str
    reason: str

    def clear_and_material(self, send_materiality=("high", "medium"), send_direction=("positive", "negative")) -> bool:
        return self.relevant and self.materiality in send_materiality and self.direction in send_direction

    def line(self) -> str:
        icon = {"positive": "🟢", "negative": "🔴", "mixed": "🟡", "unclear": "⚪"}[self.direction]
        return f"{icon} Reads as <b>{self.direction}</b> ({self.materiality} impact): {self.reason}"


def _has_credentials() -> bool:
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return True
    return (Path.home() / ".config" / "anthropic").exists()       # an `ant auth login` profile


class NewsClassifier:
    """One Claude call per item; results are cached in news_item by the caller. Counts calls per day."""

    def __init__(self, enabled: bool = True, model: str = MODEL, effort: str = "low", max_calls_per_day: int = 400,
                 client=None):
        self.model, self.effort, self.max_calls = model, effort, max_calls_per_day
        self.calls, self.day = 0, date.today()
        self.error: str | None = None
        self.client = client
        if client is None and enabled:
            try:
                import anthropic                                    # noqa: PLC0415 - optional dependency
                if _has_credentials():
                    self.client = anthropic.Anthropic(timeout=30.0, max_retries=2)
                else:
                    self.error = "no Anthropic credentials (set ANTHROPIC_API_KEY or run `ant auth login`)"
            except ImportError:
                self.error = "anthropic package not installed"

    @property
    def enabled(self) -> bool:
        return self.client is not None

    def classify(self, subject: str, source: str, headline: str, body: str | None) -> Reading | None:
        """None when switched off, over the daily cap, refused, or the call failed (reason in self.error)."""
        if not self.enabled:
            return None
        if date.today() != self.day:
            self.day, self.calls = date.today(), 0
        if self.calls >= self.max_calls:
            self.error = f"daily cap of {self.max_calls} reached"
            return None
        self.calls += 1
        text = f"Subject: {subject}\nSource: {source}\nHeadline: {headline}"
        if body and body.strip() and body.strip() != headline.strip():
            text += f"\nText: {body[:4000]}"
        import anthropic                                            # noqa: PLC0415
        try:
            resp = self.client.beta.messages.create(
                model=self.model,
                max_tokens=1024,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",                                # if a safety classifier declines, retry elsewhere
                system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
                output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": SCHEMA}},
                messages=[{"role": "user", "content": text}],
            )
        except anthropic.RateLimitError:
            self.error = "rate limited"
            return None
        except anthropic.APIStatusError as exc:
            self.error = f"API error {exc.status_code}: {str(exc.message)[:120]}"
            return None
        except anthropic.APIConnectionError:
            self.error = "network error"
            return None
        if resp.stop_reason == "refusal":
            self.error = "declined"
            return None
        try:
            raw = next(b.text for b in resp.content if b.type == "text")
            d = json.loads(raw)
            self.error = None
            return Reading(bool(d["relevant"]), d["materiality"], d["direction"], d["reason"].strip())
        except (StopIteration, ValueError, KeyError) as exc:
            self.error = f"unreadable reply ({type(exc).__name__})"
            return None


def save(conn, item_id: int, r: Reading, model: str = MODEL) -> None:
    conn.execute("""UPDATE news_item SET ai_relevant = %s, ai_materiality = %s, ai_direction = %s, ai_reason = %s,
                    ai_model = %s, ai_at = now() WHERE id = %s""",
                 (r.relevant, r.materiality, r.direction, r.reason, model, item_id))
