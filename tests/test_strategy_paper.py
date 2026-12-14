from datetime import date

import pandas as pd

from services.options.strategy_paper import INSTRUMENTS, Contracts, option_fees, stop_for

GOLDM = next(i for i in INSTRUMENTS if i.key == "GOLDM")
NIFTY = next(i for i in INSTRUMENTS if i.key == "NIFTY")


class FakeKite:
    def instruments(self, ex):
        mk = lambda s, t, e: {"name": "NIFTY", "instrument_type": t, "strike": s, "expiry": e,   # noqa: E731
                              "tradingsymbol": f"N{s}{t}{e.day}", "lot_size": 65}
        return ([mk(s, t, date(2026, 12, 15)) for s in (25900, 25950, 26000) for t in ("CE", "PE")]
                + [mk(s, t, date(2026, 12, 22)) for s in (25900, 25950, 26000) for t in ("CE", "PE")]
                + [{"name": "NIFTY", "instrument_type": "FUT", "expiry": date(2026, 12, 29), "tradingsymbol": "NFUT",
                    "strike": 0, "lot_size": 65}])


def test_first_otm_strike_and_expiry_at_least_three_days_out():
    c = Contracts(FakeKite(), date(2026, 12, 14))
    ce, exp = c.pick(NIFTY, 1, 25930.0)
    pe, _ = c.pick(NIFTY, -1, 25930.0)
    assert exp == date(2026, 12, 22)                       # tomorrow's weekly is too close
    assert (ce["strike"], ce["instrument_type"]) == (25950, "CE") and (pe["strike"], pe["instrument_type"]) == (25900, "PE")


def test_cross_stop_from_three_bars_with_minimum_and_maximum():
    f = pd.DataFrame({"low": [99.0, 99.5, 99.8], "high": [100.2, 100.3, 100.4], "atr": [0.3] * 3})
    assert stop_for(f, 2, 1, 100.0, GOLDM) == 99.0
    f2 = f.assign(low=[99.9, 99.95, 99.95])
    assert round(stop_for(f2, 2, 1, 100.0, GOLDM), 3) == 99.8   # widened to the 0.2% minimum
    f3 = f.assign(low=[97.0, 99.5, 99.8])
    assert stop_for(f3, 2, 1, 100.0, GOLDM) is None              # 3% away: skipped


def test_option_fees_sell_side_tax():
    buy, sell = option_fees("NFO", 10000, True), option_fees("NFO", 10000, False)
    assert 27 < buy < 29 and sell - buy > 9                       # 0.1% STT on the sell side
    assert option_fees("MCX", 10000, False) < sell                # CTT 0.05%
