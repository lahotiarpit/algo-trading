import numpy as np
import pandas as pd

from services.intraday.mtbpm import align, higher_tf
from services.intraday.vwap_stocks import load_cfg, simulate_stock

C = load_cfg()


def five_min(day="2026-12-10", n=75, start=100.0):
    ts = [pd.Timestamp(f"{day} 09:15") + pd.Timedelta(minutes=5 * i) for i in range(n)]
    px = start + np.arange(n) * 0.1
    return pd.DataFrame({"ts": ts, "open": px, "high": px + 0.05, "low": px - 0.05, "close": px, "volume": 100.0})


def test_higher_timeframe_bar_only_used_after_it_closes():
    df = five_min()
    h60 = higher_tf(df, 60)
    assert list(h60.ts.dt.strftime("%H:%M"))[:2] == ["09:15", "10:15"]
    out = align(df, h60, "h_", ["close"])
    at = out.set_index(out.ts.dt.strftime("%H:%M"))["h_close"]
    assert np.isnan(at["10:05"])                          # 09:15-10:15 bar not finished at 10:10
    assert at["10:10"] == df.close.iloc[11]               # bar ending 10:15 closes with the 10:10 bar
    assert at["11:05"] == df.close.iloc[11]               # still the 09:15 bar until 11:15


def test_atr_stop_replaces_three_bar_stop():
    df = five_min(n=10)
    df["day"], df["hhmm"], df["rel_vol"] = df.ts.dt.date, df.ts.dt.strftime("%H:%M"), 2.0
    sig = pd.Series(0, index=df.index)
    sig[3] = 1
    dist = np.full(len(df), 0.5)
    t = simulate_stock("X", df, sig, C, 0, stop_dist=dist)[0]
    assert t.entry == df.open[4] and round(t.entry - t.stop, 6) == 0.5
