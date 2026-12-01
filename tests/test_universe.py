import numpy as np
import pandas as pd

from services.backtester.candidates import _scan_one
from services.scanner.vcp import VcpConfig
from services.universe.liquid import UniverseConfig, build_membership, membership_mask, rebalance_dates
from tests.test_scanner import vcp_series

CAL = pd.bdate_range("2024-01-01", "2024-12-31")
CFG = UniverseConfig(name="T", pool="P", size=2, enter_within_rank=1, keep_until_rank=3, lookback_sessions=20,
                     min_coverage=0.9, start="2024-02-01")


def table(values: dict) -> pd.DataFrame:
    return pd.DataFrame({t: pd.Series(v, index=CAL, dtype=float) for t, v in values.items()})


def test_rebalance_dates_are_first_session_of_each_month():
    d = rebalance_dates(CAL, "2024-02-01")
    assert d[0] == pd.Timestamp("2024-02-01") and d[1] == pd.Timestamp("2024-03-01")
    assert len(d) == 11


def test_top_n_by_median_value_with_coverage_rule():
    v = table({1: 100.0, 2: 90.0, 3: 80.0, 4: 1000.0})
    v.loc[CAL[::3], 4] = np.nan  # stock 4 is huge but trades on only ~2/3 of days
    p = build_membership(v, CAL, CFG)
    first = p[p["valid_from"] == pd.Timestamp("2024-02-01")]["token"].tolist()
    assert sorted(first) == [1, 2]


def test_uses_only_data_before_rebalance_date():
    vals = {1: 100.0, 2: 90.0, 3: 10.0}
    v = table(vals)
    v.loc["2024-03-01":, 3] = 10_000.0  # stock 3 explodes ON the March rebalance date
    p = build_membership(v, CAL, CFG)
    joined_3 = p[p["token"] == 3]["valid_from"].min()
    assert joined_3 > pd.Timestamp("2024-03-01")  # can't join on the day its own data appears


def test_hysteresis_keeps_member_within_buffer_and_records_leave_date():
    v = table({1: 100.0, 2: 90.0, 3: 80.0, 4: 70.0})
    v.loc["2024-04-01":, 3] = 95.0   # 3 overtakes 2 but only to rank 2 (< entry rank 1): 2 stays (buffer)
    v.loc["2024-07-01":, 4] = 200.0  # 4 becomes #1 (enters); 2 falls to rank 4 (> keep 3) -> leaves
    p = build_membership(v, CAL, CFG)
    two = p[p["token"] == 2].iloc[0]
    assert two["valid_from"] == pd.Timestamp("2024-02-01")
    assert pd.Timestamp("2024-07-01") < two["valid_to"] <= pd.Timestamp("2024-09-02")
    assert p[p["token"] == 3].empty   # never strong enough to displace a buffered member
    mask = membership_mask(p, CAL, [1, 2, 3, 4])
    assert mask.loc["2024-02-15", 2] and not mask.loc["2024-12-31", 2]
    assert mask.sum(axis=1).loc["2024-02-01":].max() == 2   # never more than `size` members


def test_non_member_days_produce_no_candidates():
    df = vcp_series()
    bench = pd.Series(100.0, index=df.index)
    cfg = VcpConfig()
    all_days = _scan_one((1, df, bench, {d: 0.9 for d in df.index}, cfg, df.index[0], None))
    assert all_days  # the synthetic VCP is eligible somewhere
    never = pd.Series(False, index=df.index)
    assert _scan_one((1, df, bench, {d: 0.9 for d in df.index}, cfg, df.index[0], never)) == []


def test_strong_entrant_displaces_worst_member():
    from services.universe.liquid import select
    rank = pd.Series({10: 1.0, 1: 2.0, 2: 3.0})
    assert select(rank, {1, 2}, CFG) == {10, 1}   # 10 enters at #1, worst member 2 goes
    assert select(pd.Series({1: 1.0}), {1, 2}, CFG) == {1}   # 2 has no data: drops; nothing to fill
