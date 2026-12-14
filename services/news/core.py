"""Pure logic for the news watcher: priority, matching headlines to stocks, price/volume shocks.

No network or database here, so everything is unit-tested.
"""
from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

SESSION_OPEN, SESSION_CLOSE = time(9, 15), time(15, 30)
SESSION_MIN = 375
# Share of a normal day's volume traded by N minutes after the open (NSE volume is front- and back-loaded,
# so a straight line would call every morning "unusual").
VOLUME_CURVE = ((0, 0.0), (15, 0.09), (30, 0.15), (60, 0.25), (120, 0.40), (180, 0.52), (240, 0.63),
                (300, 0.75), (345, 0.86), (375, 1.0))


def expected_volume_fraction(minutes: float) -> float:
    for (m0, f0), (m1, f1) in zip(VOLUME_CURVE, VOLUME_CURVE[1:]):
        if minutes <= m1:
            return f0 + (f1 - f0) * (max(minutes, m0) - m0) / (m1 - m0)
    return 1.0

# Words too common (or too ambiguous) to identify a company on their own.
COMMON = {"INDIA", "BANK", "POWER", "ENERGY", "FINANCE", "CAPITAL", "INDUSTRIES", "TECH", "LIFE", "GAS", "OIL",
          "STEEL", "MOTORS", "CEMENT", "LABS", "PHARMA", "INFRA", "GOLD", "SOLAR", "GREEN", "BSE", "NSE",
          "IDEA", "STAR", "UNITED", "ASIAN", "PAGE", "TATA", "ADANI", "BAJAJ", "HERO", "INDIAN", "NATIONAL",
          "STATE", "UNION", "CENTRAL", "GLOBAL", "PRESTIGE", "PHOENIX", "SUPREME", "CANARA"}
STOP = {"OF", "AND", "&", "THE", "FOR", "(I)", "(INDIA)"}
SUFFIX = re.compile(r"\b(LIMITED|LTD\.?|L|\(I\)|\(INDIA\)|CO\.?|CORPN?\.?|CORPORATION|COMPANY)\s*$", re.I)


@dataclass(frozen=True)
class Item:
    source: str
    ext_id: str
    headline: str
    published_at: datetime | None
    url: str | None = None
    body: str | None = None
    category: str | None = None
    symbol: str | None = None          # set when the source names the stock (NSE filings)


ROUTINE_BODY = re.compile(r"\b(ESOP|ESOS|ESPS|employee stock option)", re.I)


def priority(item: Item, high_cats: list[str], ignore_cats: list[str], high_words: list[str]) -> str:
    if item.category is not None:      # exchange filing: decided by its category
        c = item.category.lower()
        if any(x in c for x in ignore_cats) or ("allotment" in c and ROUTINE_BODY.search(item.body or "")):
            return "IGNORE"
        if any(x in c for x in high_cats):
            return "HIGH"
        return "NORMAL"
    text = f" {item.headline.lower()} "
    return "HIGH" if any(re.search(rf"\b{re.escape(w)}\b", text) for w in high_words) else "NORMAL"


def clean_name(name: str) -> str:
    prev = None
    name = name.strip()
    while prev != name:
        prev, name = name, SUFFIX.sub("", name).strip()
    return name


def build_aliases(stocks: dict[str, str], extra: dict[str, list[str]]) -> list[tuple[re.Pattern, str]]:
    """stocks: symbol -> Kite name. Returns (case-insensitive whole-word pattern, symbol), longest first."""
    pairs: dict[str, str] = {}
    for sym, name in stocks.items():
        n = clean_name(name or "")
        if n and (len(n.split()) >= 2 or (len(n) >= 5 and n.upper() not in COMMON)):
            pairs.setdefault(n.lower(), sym)
        words = n.split()
        if len(words) >= 3:                 # "APL APOLLO TUBES" -> "APL Apollo"; not "Bank of", "Mahindra &"
            a, b = words[0], words[1]
            if b.upper() not in STOP and not (a.upper() in COMMON and b.upper() in COMMON):
                pairs.setdefault(f"{a} {b}".lower(), sym)
        if len(sym) >= 5 and sym.isalpha() and sym.upper() not in COMMON:
            pairs.setdefault(sym.lower(), sym)
    for sym, names in (extra or {}).items():
        if sym in stocks:
            for n in names:
                pairs[n.lower()] = sym
    out = []
    for alias in sorted(pairs, key=len, reverse=True):
        # Short aliases (acronyms like RIL, HUL) must match in their original case.
        flags = 0 if len(alias) <= 4 else re.I
        word = alias.upper() if len(alias) <= 4 else alias
        out.append((re.compile(rf"(?<![\w&]){re.escape(word)}(?![\w&])", flags), pairs[alias]))
    return out


def match(text: str, aliases: list[tuple[re.Pattern, str]]) -> list[str]:
    found: list[str] = []
    for pat, sym in aliases:
        if sym not in found and pat.search(text):
            found.append(sym)
    return found


def in_session(now: datetime) -> bool:
    return now.weekday() < 5 and SESSION_OPEN <= now.time() <= SESSION_CLOSE


def elapsed_min(now: datetime) -> float:
    start = datetime.combine(now.date(), SESSION_OPEN, now.tzinfo)
    return max(0.0, min(SESSION_MIN, (now - start).total_seconds() / 60))


@dataclass
class Quote:
    ltp: float
    prev_close: float
    volume: float


@dataclass
class Shock:
    symbol: str
    kind: str                       # DAY_MOVE | FAST_MOVE | VOLUME
    text: str
    detail: dict


@dataclass
class ShockDetector:
    day_levels: list[float]
    fast_pct: float
    fast_window_min: float
    fast_cooldown_min: float
    vol_levels: list[float]
    min_elapsed_min: float
    avg_volume: dict[str, float] = field(default_factory=dict)        # 20-day average daily volume
    _hist: dict[str, deque] = field(default_factory=dict)
    _fired: set = field(default_factory=set)
    _fast_last: dict[str, datetime] = field(default_factory=dict)
    _day: object = None

    def update(self, quotes: dict[str, Quote], now: datetime) -> list[Shock]:
        if self._day != now.date():
            self._day, self._fired, self._hist, self._fast_last = now.date(), set(), {}, {}
        out: list[Shock] = []
        el = elapsed_min(now)
        for sym, q in quotes.items():
            if not q.ltp or not q.prev_close:
                continue
            day = (q.ltp / q.prev_close - 1) * 100
            for lvl in sorted(self.day_levels, reverse=True):
                if abs(day) >= lvl:
                    key = (sym, "DAY", lvl if day > 0 else -lvl)
                    if key not in self._fired:
                        # mark this and every lower level, so a gap to +8% sends one alert, not three
                        for l2 in self.day_levels:
                            if l2 <= lvl:
                                self._fired.add((sym, "DAY", l2 if day > 0 else -l2))
                        out.append(Shock(sym, "DAY_MOVE", f"{day:+.1f}% today", {"pct": round(day, 2), "level": lvl}))
                    break
            h = self._hist.setdefault(sym, deque())
            h.append((now, q.ltp))
            while h and (now - h[0][0]) > timedelta(minutes=self.fast_window_min):
                h.popleft()
            if len(h) >= 2:
                ref = min(h, key=lambda x: x[1]) if q.ltp >= h[0][1] else max(h, key=lambda x: x[1])
                fast = (q.ltp / ref[1] - 1) * 100
                last = self._fast_last.get(sym)
                if abs(fast) >= self.fast_pct and (last is None or now - last >= timedelta(minutes=self.fast_cooldown_min)):
                    self._fast_last[sym] = now
                    mins = max(1, round((now - ref[0]).total_seconds() / 60))
                    out.append(Shock(sym, "FAST_MOVE", f"{fast:+.1f}% in {mins} min",
                                     {"pct": round(fast, 2), "minutes": mins}))
            avg = self.avg_volume.get(sym)
            if avg and el >= self.min_elapsed_min and q.volume:
                ratio = q.volume / (avg * expected_volume_fraction(el))
                for lvl in sorted(self.vol_levels, reverse=True):
                    if ratio >= lvl:
                        key = (sym, "VOL", lvl)
                        if key not in self._fired:
                            for l2 in self.vol_levels:
                                if l2 <= lvl:
                                    self._fired.add((sym, "VOL", l2))
                            out.append(Shock(sym, "VOLUME", f"volume {ratio:.1f}× usual for this time",
                                             {"ratio": round(ratio, 2), "level": lvl}))
                        break
        return out
