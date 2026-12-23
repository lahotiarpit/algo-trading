import numpy as np
import pandas as pd

from services.research import round3 as r3


def _mx(prices):
    f = pd.DataFrame(np.asarray(prices, float), index=pd.date_range("2024-01-01", periods=len(prices)).date)
    return {k: f.copy() for k in ("open", "high", "low", "close")}


def test_noise_area_enters_on_breakout_and_holds_to_square_off():
    flat = [100 + 0.1 * (np.arange(375) % 2) for _ in range(15)]
    trend = 100 * (1 + 0.02 * np.arange(375) / 374)
    t = r3.noise_area(_mx(flat + [trend]))
    last = t[t["day"] == t["day"].max()]
    assert len(last) == 1 and last.iloc[0]["side"] == 1
    assert np.isclose(last.iloc[0]["gross"], trend[360] / trend[30] - 1)


def test_noise_area_ignores_later_prices_when_deciding():
    flat = [100 + 0.1 * (np.arange(375) % 2) for _ in range(15)]
    trend = 100 * (1 + 0.02 * np.arange(375) / 374)
    crash = trend.copy()
    crash[361:] = 50                                        # after the 15:15 exit: must not matter
    a, b = r3.noise_area(_mx(flat + [trend])), r3.noise_area(_mx(flat + [crash]))
    assert np.allclose(a["gross"], b["gross"])


def test_overnight_charges_carry_for_each_calendar_night():
    t = r3.overnight(_mx([[100] * 375, [101] * 375]), carry_pct=0.1)
    assert np.isclose(t.iloc[0]["gross"], 0.01 - 0.001)


def _day(rows):
    return pd.DataFrame(rows, columns=["hhmm", "open", "high", "low", "close"])


def test_in_play_long_stop_and_square_off():
    win = _day([("09:15", 100, 101, 100, 101), ("09:20", 101, 102, 100.8, 102), ("15:15", 105, 105, 105, 105)])
    assert r3.in_play_day(win, 1, 0) == (101, 100, 105, "SQUARE_OFF")
    lose = _day([("09:15", 100, 101, 100, 101), ("09:20", 101, 102, 100.8, 102), ("09:25", 99, 99, 98, 98)])
    assert r3.in_play_day(lose, 1, 0) == (101, 100, 99, "STOP")
    never = _day([("09:15", 100, 101, 100, 101), ("09:20", 100, 100.5, 99, 100), ("15:15", 100, 100, 100, 100)])
    assert r3.in_play_day(never, 1, 0) is None
