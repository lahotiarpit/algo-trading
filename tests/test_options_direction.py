import numpy as np
import pandas as pd
import pytest

from services.options.direction_test import HOLD, atm_premium, option_returns, signals


def test_premium_matches_known_black_scholes_value_and_parity():
    call, put = atm_premium(0.20, 0.05, sessions=252)                # textbook: S=K=100, 1 year
    assert (call * 100, put * 100) == (pytest.approx(10.4506, abs=1e-3), pytest.approx(5.5735, abs=1e-3))


def test_bought_next_close_and_paid_at_expiry():
    idx = pd.bdate_range("2024-01-01", periods=120)
    rng = np.random.default_rng(1)
    C = pd.DataFrame({"A": 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 120)))}, index=idx)
    R = option_returns(C, 0.0, 1.0, 0.0)
    vol = np.log(C.A / C.A.shift(1)).iloc[21:81].std() * 252 ** 0.5   # the 60 returns known at t=80
    move = C.A.iloc[81 + HOLD] / C.A.iloc[81] - 1
    assert R["call"].A.iloc[80] == pytest.approx(max(move, 0) / atm_premium(vol, 0.0)[0] - 1)
    assert R["put"].A.iloc[80] == pytest.approx(max(-move, 0) / atm_premium(vol, 0.0)[1] - 1)


def test_signals_do_not_use_future_prices():
    idx = pd.bdate_range("2023-01-01", periods=300)
    C = pd.DataFrame({"UP": np.linspace(100, 300, 300), "DN": np.linspace(300, 100, 300)}, index=idx)
    b = pd.Series(100.0, index=idx)
    up, down = signals(C, b)
    assert up.UP.iloc[-1] and down.DN.iloc[-1] and not up.DN.any() and not down.UP.any()
    C2 = C.copy()
    C2.iloc[260:] = 1.0
    assert signals(C2, b)[0].iloc[:260].equals(up.iloc[:260])


def test_clean_drops_special_sessions_and_corrupted_stocks():
    from services.options.direction_test import clean
    idx = pd.bdate_range("2024-01-01", periods=100)
    C = pd.DataFrame(100.0, index=idx, columns=[f"S{k}" for k in range(10)])
    C.loc[idx[::2], "S9"] = 20.0                                      # flips between two price scales
    C.iloc[50, 1:] = np.nan                                          # Diwali-style session
    out = clean(C)
    assert len(out) == 99 and "S9" not in out and out.shape[1] == 9
