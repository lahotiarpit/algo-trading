import pandas as pd

from services.intraday.orb_model import attach_nifty, day_trades, score
from services.intraday.vwap_stocks import load_cfg

C = load_cfg()
GOOD = dict(vwap=100.5, ema_f=101.0, ema_s=100.0, rsi=60.0, rsi_prev=58.0, macd=1.0, macd_sig=0.5, macd_prev=0.8,
            sig_prev=0.5, adx=25.0, pdi=30.0, mdi=10.0, st_up=True, rel_vol=2.0, bias=1, rs=1.0, rs_prev3=0.5,
            atr=0.6, atr_pct=0.6, atr_ref=0.5)


def day(path, **over):
    """path: (open, high, low, close) per 5-minute bar from 09:15."""
    ts = [pd.Timestamp("2026-12-10 09:15") + pd.Timedelta(minutes=5 * i) for i in range(len(path))]
    d = pd.DataFrame(path, columns=["open", "high", "low", "close"])
    d["ts"], d["hhmm"], d["day"] = ts, [t.strftime("%H:%M") for t in ts], ts[0].date()
    for k, v in {**GOOD, **over}.items():
        d[k] = v
    return d


OR = [(100, 100.5, 99.8, 100.2)] * 3                      # opening range high 100.5
SETUP = [(100.3, 100.9, 100.3, 100.85),                   # 09:30 breakout, closes near its high (CLV 0.92)
         (100.8, 100.85, 100.52, 100.7),                  # 09:35 retest: low within 0.1% of 100.5, close above
         (100.7, 101.0, 100.65, 100.95)]                  # 09:40 confirmation: close above retest high


def stats():
    return dict.fromkeys(["breakouts", "false_breakouts", "retests", "confirmed", "below_score", "failed_mandatory",
                          "passed"], 0)


def test_breakout_retest_confirmation_enters_next_bar_and_hits_2r():
    st = stats()
    d = day(OR + SETUP + [(101.0, 101.0, 100.9, 101.0), (101.0, 102.0, 100.9, 101.9)])
    t = day_trades("X", d, C, 0, st)
    # entry 101.0 at 09:45; stop = lowest low retest..confirmation = 100.52 -> risk 0.48 (0.475%), target 101.96
    assert len(t) == 1 and t[0].entry == 101.0 and round(t[0].stop, 2) == 100.52
    assert t[0].reason == "TARGET" and round(t[0].exit, 2) == 101.96
    assert st["breakouts"] == 1 and st["retests"] == 1 and st["confirmed"] == 1 and st["passed"] == 1


def test_mandatory_blocks_long_against_bearish_nifty_and_negative_rs():
    for over in ({"bias": -1}, {"rs": -0.2}, {"vwap": 102.0}):
        st = stats()
        assert day_trades("X", day(OR + SETUP + [(101, 101, 100.9, 101)] * 2, **over), C, 0, st) == []
        assert st["failed_mandatory"] + st["below_score"] == 1


def test_score_weights_add_to_100_and_t_half_credit():
    d = day(OR + SETUP)
    s, comp = score(d.iloc[5], d.iloc[3], 1)
    assert s == 100
    s2, comp2 = score(day(OR + SETUP, ema_f=99.0).iloc[5], d.iloc[3], 1)
    assert comp2["T"] == 50 and s2 == 100 - 0.15 * 50


def test_false_breakout_counted_when_it_closes_back_inside():
    st = stats()
    d = day(OR + [(100.3, 100.9, 100.3, 100.85), (100.8, 100.8, 100.1, 100.2)] + [(100.2, 100.3, 100.1, 100.2)] * 3)
    day_trades("X", d, C, 0, st)
    assert st["breakouts"] == 1 and st["false_breakouts"] == 1 and st["passed"] == 0


def test_nifty_bias_only_from_completed_15_minute_bars():
    df = pd.DataFrame({"ts": pd.to_datetime(["2026-12-10 09:25", "2026-12-10 09:30"]), "day": [pd.Timestamp("2026-12-10").date()] * 2})
    n5 = pd.DataFrame({"ts": df["ts"], "n_close": [1.0, 1.0], "n_prev": [1.0, 1.0]})
    n15 = pd.DataFrame({"avail": pd.to_datetime(["2026-12-10 09:30"]), "bias": [1]})   # 09:15 bar closes 09:30
    out = attach_nifty(df, n5, n15)
    assert list(out["bias"]) == [1, 1]                    # 09:25 bar ends 09:30: that 15-minute bar has just closed
    n15b = pd.DataFrame({"avail": pd.to_datetime(["2026-12-10 09:45"]), "bias": [1]})
    assert list(attach_nifty(df, n5, n15b)["bias"]) == [0, 0]
