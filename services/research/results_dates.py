"""Download results-day dates (board meetings held to approve financial results) from NSE.

    .venv/bin/python -m services.research.results_dates          # all stocks ever in LIQUID200 -> data/research/results_dates.csv

One request per stock, one per second. A date is kept when the meeting's purpose or description mentions
financial results; duplicate notices of the same meeting are dropped.
"""
from __future__ import annotations

import csv
import json
import time
import urllib.request
from datetime import datetime

from services.news.sources import HEADERS
from shared.utils.settings import ROOT, database_url, load_env

OUT = ROOT / "data" / "research" / "results_dates.csv"
URL = "https://www.nseindia.com/api/corporate-board-meetings?index=equities&symbol={s}&from_date=01-01-2016&to_date={t}"


def parse(rows: list[dict]) -> list[str]:
    out = set()
    for r in rows:
        text = f"{r.get('bm_purpose', '')} {r.get('bm_desc', '')}".lower()
        if "financial result" in text and r.get("bm_date"):
            out.add(datetime.strptime(r["bm_date"], "%d-%b-%Y").date().isoformat())
    return sorted(out)


def main() -> int:
    load_env()
    import psycopg
    from services.universe.liquid import load_periods
    with psycopg.connect(database_url()) as conn:
        toks = load_periods(conn, "LIQUID200")["token"].unique().tolist()
        syms = sorted({s for (s,) in conn.execute("SELECT tradingsymbol FROM instrument WHERE instrument_token = ANY(%s)",
                                                   ([int(t) for t in toks],))})
    done = set()
    if OUT.exists():
        done = {r["symbol"] for r in csv.DictReader(OUT.open())}
    new = not OUT.exists()
    f = OUT.open("a", newline="")
    w = csv.writer(f)
    if new:
        w.writerow(["symbol", "results_date"])
    to = datetime.now().strftime("%d-%m-%Y")
    for n, s in enumerate(syms, 1):
        if s in done:
            continue
        try:
            req = urllib.request.Request(URL.format(s=urllib.request.quote(s), t=to), headers=HEADERS)
            with urllib.request.urlopen(req, timeout=40) as r:
                dates = parse(json.loads(r.read()))
        except Exception as exc:  # noqa: BLE001 - note it and carry on
            print(f"{s}: failed ({type(exc).__name__})", flush=True)
            time.sleep(3)
            continue
        for d in dates:
            w.writerow([s, d])
        f.flush()
        print(f"{n}/{len(syms)} {s}: {len(dates)} dates", flush=True)
        time.sleep(1)
    f.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
