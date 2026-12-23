from datetime import date

import pandas as pd

from dataclasses import replace

import numpy as np

from services.intraday.vwap_stocks import load_cfg
from services.options.strategy_paper import INSTRUMENTS, Contracts, mtbpm_frame, option_fees, stop_for

GOLDM = next(i for i in INSTRUMENTS if i.key == "GOLDM")
CROSS = replace(GOLDM, strategy="ema_cross", supertrend=False, min_stop_pct=0.2)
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
    assert stop_for(f, 2, 1, 100.0, CROSS) == 99.0
    f2 = f.assign(low=[99.9, 99.95, 99.95])
    assert round(stop_for(f2, 2, 1, 100.0, CROSS), 3) == 99.8   # widened to the 0.2% minimum
    f3 = f.assign(low=[97.0, 99.5, 99.8])
    assert stop_for(f3, 2, 1, 100.0, CROSS) is None              # 3% away: skipped


def test_option_fees_sell_side_tax():
    buy, sell = option_fees("NFO", 10000, True), option_fees("NFO", 10000, False)
    assert 27 < buy < 29 and sell - buy > 9                       # 0.1% STT on the sell side
    assert option_fees("MCX", 10000, False) < sell                # CTT 0.05%


def test_mcx_instruments_use_mtbpm_supertrend_with_03pct_minimum_stop():
    mcx = {i.key: i for i in INSTRUMENTS if i.exchange == "MCX"}
    assert set(mcx) == {"GOLDM", "CRUDEOIL", "NATURALGAS"}
    assert all(i.strategy == "mtbpm_st" and i.supertrend and i.min_stop_pct == 0.3 for i in mcx.values())
    assert mcx["NATURALGAS"].multiplier == 1250
    f = pd.DataFrame({"low": [99.0] * 3, "high": [101.0] * 3, "atr": [0.1] * 3})   # 1.5 x ATR = 0.15%
    assert round(stop_for(f, 2, 1, 100.0, GOLDM), 3) == 99.7    # widened to the 0.3% minimum
    assert round(stop_for(f, 2, -1, 100.0, GOLDM), 3) == 100.3


def test_supertrend_only_removes_signals_against_it():
    rng = np.random.default_rng(0)                              # trending legs with volume spikes: MTBPM fires 3 times
    ts = pd.concat([pd.Series(pd.date_range(f"2026-11-{d:02d} 09:00", periods=160, freq="5min"))
                    for d in range(2, 28) if pd.Timestamp(2026, 11, d).weekday() < 5], ignore_index=True)
    drift = np.repeat(rng.choice([-1, 1], len(ts) // 80 + 1), 80)[:len(ts)] * 0.0006
    close = 100 * np.exp(np.cumsum(drift + rng.normal(0, 0.0015, len(ts))))
    op = np.r_[close[0], close[:-1]]
    vol = rng.integers(100, 300, len(ts)).astype(float)
    vol[rng.random(len(ts)) < 0.15] *= 4
    df5 = pd.DataFrame({"ts": ts, "open": op, "high": np.maximum(op, close) * 1.0004,
                        "low": np.minimum(op, close) * 0.9996, "close": close, "volume": vol})
    c = load_cfg()
    f, plain = mtbpm_frame(df5, c, replace(GOLDM, supertrend=False))
    _, st = mtbpm_frame(df5, c, GOLDM)
    assert (plain != 0).sum() > (st != 0).sum() > 0
    assert ((st != 0) <= (plain != 0)).all()                    # a subset of the plain signals
    assert not ((st == 1) & ~f.st_up).any() and not ((st == -1) & f.st_up).any()


def _ob(hhmm, o, h, lo, c, day=21):
    from datetime import datetime
    from services.commodities.core import IST
    hh, mm = map(int, hhmm.split(":"))
    return {"date": datetime(2026, 12, day, hh, mm, tzinfo=IST), "open": o, "high": h, "low": lo, "close": c}


def test_replay_option_exit_order_and_pricing():
    from services.options.strategy_paper import replay_option_exit
    opt = [_ob("18:30", 1550, 1560, 1540, 1555), _ob("18:35", 1555, 1600, 1500, 1590), _ob("23:30", 1450, 1460, 1440, 1455)]
    # short (bought put): stop above, target below
    calm = [_ob("18:30", 124250, 124300, 124200, 124260), _ob("23:30", 124300, 124320, 124280, 124300)]
    px, why, at, u = replay_option_exit(calm, opt, 124629.8, 123511.5, -1, "23:30")
    assert (px, why, at.strftime("%H:%M"), u) == (1450, "SQUARE_OFF", "23:30", 124300)       # option open at square-off
    both = [_ob("18:35", 124250, 124700, 123500, 124000)]
    assert replay_option_exit(both, opt, 124629.8, 123511.5, -1, "23:30")[:2] == (1500, "STOP")  # both touched: stop, option low
    tgt = [_ob("18:35", 124250, 124300, 123500, 123600)]
    assert replay_option_exit(tgt, opt, 124629.8, 123511.5, -1, "23:30")[:2] == (1590, "TARGET")
    thin = [_ob("20:00", 124250, 124700, 124200, 124600)]                                   # no option trade in that bar
    assert replay_option_exit(thin, opt, 124629.8, 123511.5, -1, "23:30")[:2] == (1590, "STOP")
    assert replay_option_exit(calm[:1], opt, 124629.8, 123511.5, -1, "23:30") is None


def test_settle_missed_squares_off_yesterdays_trade_in_its_session(test_db):
    from datetime import datetime
    from services.commodities.core import IST
    from services.options import strategy_paper as sp
    conn = test_db
    conn.autocommit = True
    conn.execute((sp.ROOT / "sql" / "019_strategy_paper.sql").read_text())
    tid = conn.execute("""INSERT INTO strategy_paper_trade (trade_date, strategy, signal_symbol, option_symbol, exchange,
                              side, units, signal_bar, entry_at, entry_price, underlying_entry, stop, target, fees)
                          VALUES ('2026-12-21', 'mtbpm_st', 'GOLDM27JANFUT', 'GOLDM26DEC124000PE', 'MCX', 'SHORT', 10,
                                  '2026-12-21 18:20', %s, 1548, 124257, 124629.771, 123511.458, 31.72) RETURNING id""",
                       (datetime(2026, 12, 21, 18, 28, 24, tzinfo=IST),)).fetchone()[0]
    asked = []

    class K:
        def ltp(self, keys):
            return {"MCX:GOLDM27JANFUT": {"instrument_token": 1}, "MCX:GOLDM26DEC124000PE": {"instrument_token": 2}}

        def historical_data(self, token, start, end, interval):
            asked.append((token, start, end, interval))
            if token == 1:
                return [_ob("23:25", 124300, 124350, 124250, 124310), _ob("23:30", 124320, 124330, 124290, 124300)]
            return [_ob("23:25", 1470, 1475, 1465, 1468), _ob("23:30", 1460, 1462, 1455, 1458)]

    out = sp.settle_missed(conn, K(), datetime(2026, 12, 21, 23, 20), datetime(2026, 12, 22, 9, 5))
    assert len(out) == 1 and "SQUARE_OFF" in out[0]
    assert asked[0] == (1, datetime(2026, 12, 21, 23, 20), datetime(2026, 12, 21, 23, 35), "5minute")   # its session only
    px, why, at, u, fee, pnl, status = conn.execute("SELECT exit_price, exit_reason, exit_at, underlying_exit, fees, pnl, "
                                                    "status FROM strategy_paper_trade WHERE id=%s", (tid,)).fetchone()
    assert (float(px), why, float(u), status) == (1460, "SQUARE_OFF", 124320, "CLOSED")
    assert at.astimezone(IST).strftime("%d %H:%M") == "21 23:30"
    assert float(fee) == round(31.72 + sp.option_fees("MCX", 14600, False), 2)
    assert float(pnl) == round((1460 - 1548) * 10 - float(fee), 2)
    assert "settled late" in conn.execute("SELECT body FROM alert_outbox WHERE kind = 'paper_strategy'").fetchone()[0]
