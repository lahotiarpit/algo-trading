"""Fetch news items: NSE corporate filings (JSON) and RSS headline feeds. Parsing is separate for tests."""
from __future__ import annotations

import html
import json
import re
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

from services.news.core import Item

IST = ZoneInfo("Asia/Kolkata")
NSE_URL = "https://www.nseindia.com/api/corporate-announcements?index=equities"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/120 Safari/537.36",
    "Accept": "application/json, application/xml, text/xml, */*",
    "Referer": "https://www.nseindia.com/companies-listing/corporate-filings-announcements",
}
TAG = re.compile(r"<[^>]+>")


def _text(x: str | None) -> str:
    """Feeds are sometimes escaped twice (&amp;#x27;): unescape until stable, drop tags and odd spacing."""
    x = x or ""
    for _ in range(3):
        y = html.unescape(x)
        if y == x:
            break
        x = y
    return " ".join(TAG.sub("", x).split())


def _get(url: str, timeout: float = 15) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=timeout) as r:
        return r.read()


def parse_nse(raw: bytes) -> list[Item]:
    out = []
    for x in json.loads(raw):
        try:
            ts = datetime.strptime(x.get("an_dt") or x.get("exchdisstime"), "%d-%b-%Y %H:%M:%S").replace(tzinfo=IST)
        except (TypeError, ValueError):
            ts = None
        text = (x.get("attchmntText") or "").strip()
        out.append(Item(source="NSE", ext_id=str(x.get("seq_id") or f"{x.get('symbol')}:{x.get('an_dt')}"),
                        headline=x.get("desc") or "Announcement", body=text or None,
                        published_at=ts, url=x.get("attchmntFile"), category=x.get("desc") or "",
                        symbol=x.get("symbol")))
    return out


def parse_rss(raw: bytes, source: str) -> list[Item]:
    out = []
    for it in ET.fromstring(raw).iter("item"):
        title = _text(it.findtext("title"))
        if not title:
            continue
        link = (it.findtext("link") or "").strip() or None
        try:
            ts = parsedate_to_datetime(it.findtext("pubDate"))
        except (TypeError, ValueError):
            ts = None
        desc = _text(it.findtext("description")) or None
        out.append(Item(source=source, ext_id=(it.findtext("guid") or link or title)[:500], headline=title,
                        published_at=ts, url=link, body=desc))
    return out


def fetch_nse() -> list[Item]:
    return parse_nse(_get(NSE_URL))


def fetch_rss(name: str, url: str) -> list[Item]:
    return parse_rss(_get(url), name)
