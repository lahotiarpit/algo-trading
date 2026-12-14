from datetime import datetime

from services.commodities.core import IST
from services.options.mcx_paper import (check_levels, exit_reason, fees, leg_pnl, load_paper_cfg, split,
                                        square_off_time)

C = load_paper_cfg()["charges"]


def test_exit_rules_long_and_short():
    assert exit_reason("LONG", 7339, 7480, 7340, "12:00", None) == "STOP"
    assert exit_reason("LONG", 7480, 7480, 7340, "12:00", None) == "TARGET"
    assert exit_reason("SHORT", 7441, 7290, 7440, "12:00", None) == "STOP"
    assert exit_reason("SHORT", 7290, 7290, 7440, "12:00", None) == "TARGET"
    assert exit_reason("SHORT", 7400, 7290, 7440, "23:41", None) is None           # overnight
    assert exit_reason("SHORT", 7400, 7290, 7440, "23:41", "23:40") == "SQUARE_OFF"


def test_square_off_follows_mcx_close():
    assert square_off_time(datetime(2026, 12, 11, 12, tzinfo=IST), 15) == "23:40"
    assert square_off_time(datetime(2026, 7, 10, 12, tzinfo=IST), 15) == "23:15"


def test_level_checks_and_split():
    assert check_levels("SHORT", 7390, 7440, [7290]) == []
    assert len(check_levels("SHORT", 7390, 7340, [7490])) == 2
    assert check_levels("LONG", 7390, 7340, [7480]) == []
    assert split(3, 2) == [2, 1] and split(1, 2) == [1, 0]


def test_short_pnl_and_charges():
    # sell 1 crude lot (100 bbl) at 7390, buy back at 7290: +100 points = ₹10,000 gross
    f, net = leg_pnl("SHORT", 7390, 7290, 1, 100, C)
    assert 150 < f < 200 and net == round(10000 - f, 2)
    f2, net2 = leg_pnl("LONG", 7390, 7340, 1, 100, C)                               # stopped out long
    assert net2 == round(-5000 - f2, 2)
    assert fees(729000, 739000, C) == f                                            # buy-back value is the buy side
