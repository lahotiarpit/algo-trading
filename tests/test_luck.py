import numpy as np
import pandas as pd
import pytest
import yaml

from services.backtester import luck


def noise(mean, n=500, seed=1):
    x = np.random.default_rng(seed).normal(0, 0.01, n)
    return (x - x.mean()) / x.std(ddof=1) * 0.01 + mean


def test_one_idea_matches_the_plain_significance_test():
    r = luck.score(noise(0.01 * 1.645 / np.sqrt(500)), 1)            # t = 1.645, i.e. 95% one-sided
    assert r["luck_score_pct"] == r["luck_score_one_idea_pct"] == pytest.approx(95, abs=0.5)
    assert r["luck_best_sharpe_by_chance"] == 0


def test_more_ideas_lower_the_score():
    s = [luck.score(noise(0.001), n)["luck_score_pct"] for n in (1, 5, 25, 100)]
    assert s == sorted(s, reverse=True) and s[0] > 95 > s[-1]


def test_best_by_luck_matches_simulation():
    x = np.random.default_rng(3).normal(0, 1, (1500, 25, 250))
    best = (x.mean(axis=2) / x.std(axis=2, ddof=1)).max(axis=1).mean()
    assert luck.best_by_luck(25, 250) == pytest.approx(best, rel=0.04)


def test_best_of_many_worthless_ideas_does_not_pass():
    x = np.random.default_rng(5).normal(0, 0.01, (300, 25, 250))
    top = [max(day, key=lambda s: s.mean() / s.std()) for day in x]
    alone = np.mean([luck.score(t, 1)["luck_score_pct"] >= 95 for t in top])
    fair = np.mean([luck.score(t, 25)["luck_score_pct"] >= 95 for t in top])
    assert alone > 0.5 and fair < 0.1                                # ignoring the other 24 fools you


def test_market_rise_is_not_skill():
    idx = pd.bdate_range("2021-01-01", periods=1000)
    market = pd.Series(noise(0.001, 1000), index=idx)
    r = luck.check("swing", "vcp_breakout", market + noise(0, 1000, 9) * 0.1, market)
    assert r["luck_score_one_idea_pct"] > 95 and r["luck_score_vs_benchmark_pct"] < 50
    assert "Luck is not ruled out" in luck.line(r)


def test_unlisted_idea_counts_as_one_more():
    n = sum(yaml.safe_load(luck.IDEAS.read_text())["intraday"].values())
    assert luck.ideas_tested("intraday", "mtbpm") == n
    assert luck.ideas_tested("intraday", "brand_new") == n + 1


def test_too_little_or_flat_data():
    assert "too little data" in luck.line(luck.score([0.01] * 10, 5))
    assert "luck_note" in luck.score([0.0] * 500, 5)


def test_daily_pnl_keeps_days_without_trades():
    t = pd.DataFrame({"day": [1, 1, 3], "net_pnl": [5.0, -2.0, 4.0]})
    assert luck.daily_pnl(t, [1, 2, 3]).tolist() == [3.0, 0.0, 4.0]


def test_losing_strategy_is_called_a_loss():
    assert "lost money" in luck.line(luck.score(noise(-0.001), 5))
