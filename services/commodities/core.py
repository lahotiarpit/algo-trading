"""Pure logic for the commodity tracker: contract choice, MCX session, headline matching, messages."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
NEW_YORK = ZoneInfo("America/New_York")
MCX_OPEN = time(9, 0)


def mcx_close(d: date) -> time:
    """MCX evening session follows US hours: 23:30 IST while New York is on daylight time, else 23:55."""
    noon_ny = datetime.combine(d, time(12), NEW_YORK)
    return time(23, 30) if noon_ny.dst() else time(23, 55)


def in_mcx_session(now: datetime) -> bool:
    now = now.astimezone(IST)
    return now.weekday() < 5 and MCX_OPEN <= now.time() <= mcx_close(now.date())


def pick_contract(instruments: list[dict], name: str, today: date, roll_days: int) -> dict | None:
    """Nearest future of `name` expiring more than `roll_days` days after today."""
    futs = [i for i in instruments if i.get("name") == name and i.get("instrument_type") == "FUT"
            and i["expiry"] > today + timedelta(days=roll_days)]
    return min(futs, key=lambda i: i["expiry"]) if futs else None


@dataclass
class Matcher:
    """Which commodities a headline is about: any keyword and no exclude pattern (case-insensitive)."""
    rules: dict[str, tuple[list[re.Pattern], list[re.Pattern]]]

    @classmethod
    def from_config(cls, commodities: dict) -> "Matcher":
        return cls({name: ([re.compile(p, re.I) for p in c.get("keywords") or []],
                           [re.compile(p, re.I) for p in c.get("exclude") or []])
                    for name, c in commodities.items()})

    def match(self, text: str) -> list[str]:
        out = []
        for name, (keep, drop) in self.rules.items():
            if any(p.search(text) for p in keep) and not any(p.search(text) for p in drop):
                out.append(name)
        return out


def _e(x) -> str:
    return html.escape(str(x))


def fmt_price(ltp: float | None, prev: float | None) -> str:
    if not ltp:
        return ""
    s = f"₹{ltp:,.2f}".rstrip("0").rstrip(".")
    if prev:
        s += f" ({(ltp / prev - 1) * 100:+.1f}% today)"
    return s


def news_message(c: dict, contract: str, ltp: float | None, prev: float | None,
                 source: str, headline: str, ts: datetime | None, url: str | None) -> str:
    lines = [f"{c.get('icon', '')} <b>{_e(c['label'])}</b> {fmt_price(ltp, prev)}".rstrip(),
             f"{_e(headline)}",
             f"<i>{_e(source)}{(' · ' + ts.astimezone(IST).strftime('%d %b %H:%M')) if ts else ''}"
             f"{(' · ' + _e(contract)) if contract else ''}</i>"]
    if url:
        lines.append(_e(url))
    return "\n".join(lines)


def shock_message(c: dict, contract: str, texts: list[str], ltp: float | None, prev: float | None,
                  news: list[tuple]) -> str:
    lines = [f"{c.get('icon', '')} <b>{_e(c['label'])}</b> {' · '.join(_e(t) for t in texts)}",
             f"{_e(contract)} at {fmt_price(ltp, prev)}"]
    if news:
        lines.append("Recent news:")
        for src, head, ts in news[:3]:
            lines.append(f"• {_e(src)} {ts.astimezone(IST):%d %b %H:%M}: {_e(head[:140])}")
    else:
        lines.append("No news found in the last 24 h.")
    return "\n".join(lines)
