from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services.risk_engine.risk import (
    OrderContext, RiskConfig, RiskEngine, decayed_score, position_size,
)

NOW = datetime(2026, 12, 1, 5, 0, tzinfo=timezone.utc)
CFG = RiskConfig()


def test_config_loads_from_yaml():
    cfg = RiskConfig.from_yaml(Path(__file__).parents[1] / "config" / "risk.yml")
    assert cfg.capital_inr == 1_000_000
    assert cfg.require_manual_approval is True


def test_readme_sizing_example_is_capped_by_single_position_limit():
    # README: 5,000 / 20 = 250 shares raw. 250 * 1000 = 2.5L > 20% cap (2L) -> 200.
    assert position_size(replace(CFG, max_single_position_pct=100), 1000, 980) == 250
    assert position_size(CFG, 1000, 980) == 200


def test_sizing_respects_lot_size_and_funds():
    assert position_size(replace(CFG, max_single_position_pct=100), 100, 90, lot_size=75) == 450
    assert position_size(CFG, 1000, 980, available_funds=50_000) == 50


def test_sizing_rejects_zero_risk():
    with pytest.raises(ValueError):
        position_size(CFG, 100, 100)


def test_time_decay_matches_readme_example():
    assert decayed_score(91, 0, 0.8) == 91
    assert decayed_score(91, 5, 0.8) == 87
    assert decayed_score(91, 10, 1.0) == 81


def good_ctx(**overrides) -> OrderContext:
    base = OrderContext(
        now=NOW, trading_enabled=True, broker_mode="paper", expected_broker_mode="paper",
        market_open=True, last_tick_at=NOW - timedelta(seconds=2),
        candidate_generated_at=NOW - timedelta(minutes=2), candidate_expires_at=NOW + timedelta(minutes=10),
        direction="LONG", entry_price=1000, stop_price=980, quantity=200, instrument_token=1,
        sector="IT", attempt_no=1, reference_price=1000.5, entry_low=995, entry_high=1008,
        available_funds=1_000_000, manually_approved=True,
    )
    return replace(base, **overrides)


def test_clean_order_is_approved():
    d = RiskEngine(CFG).evaluate(good_ctx())
    assert d.approved, d.violations


@pytest.mark.parametrize("override, code", [
    ({"trading_enabled": False}, "TRADING_DISABLED"),
    ({"broker_mode": "live"}, "BROKER_MODE_MISMATCH"),
    ({"market_open": False}, "MARKET_CLOSED"),
    ({"last_tick_at": NOW - timedelta(seconds=30)}, "STALE_MARKET_DATA"),
    ({"last_tick_at": None}, "STALE_MARKET_DATA"),
    ({"candidate_generated_at": NOW - timedelta(minutes=16)}, "SIGNAL_EXPIRED"),
    ({"attempt_no": 4}, "MAX_ATTEMPTS_EXCEEDED"),
    ({"has_existing_position": True}, "DUPLICATE_ORDER"),
    ({"has_unknown_order_state": True}, "DUPLICATE_ORDER"),
    ({"positions_reconciled": False}, "UNRECONCILED_POSITION"),
    ({"daily_realised_pnl": -15_000}, "MAX_DAILY_LOSS"),
    ({"strategy_pnl_today": -10_000}, "MAX_STRATEGY_LOSS"),
    ({"open_positions": 5}, "MAX_OPEN_POSITIONS"),
    ({"quantity": 250}, "MAX_POSITION_SIZE"),
    ({"sector_exposure": {"IT": 150_000}}, "MAX_SECTOR_EXPOSURE"),
    ({"sector": None}, "UNKNOWN_SECTOR"),
    ({"available_funds": 10_000}, "INSUFFICIENT_FUNDS"),
    ({"stop_price": 1010}, "INVALID_STOP"),
    ({"orders_last_minute": 10}, "MAX_ORDER_RATE"),
    ({"reference_price": 1005}, "PRICE_DEVIATION"),
    ({"reference_price": 1010, "entry_price": 1010, "stop_price": 990}, "OUTSIDE_ENTRY_RANGE"),
    ({"manually_approved": False}, "MANUAL_APPROVAL_REQUIRED"),
    ({"broker_connected": False}, "BROKER_DISCONNECTED"),
    ({"database_available": False}, "DATABASE_UNAVAILABLE"),
])
def test_each_rule_blocks(override, code):
    d = RiskEngine(CFG).evaluate(good_ctx(**override))
    assert not d.approved
    assert code in d.violations


def test_kill_switch_blocks_entries_but_allows_risk_reducing_exit():
    ctx = good_ctx(trading_enabled=False, last_tick_at=None, manually_approved=False)
    assert not RiskEngine(CFG).evaluate(ctx).approved
    assert RiskEngine(CFG).evaluate(replace(ctx, is_risk_reducing=True)).approved


def test_exit_still_blocked_when_order_state_unknown():
    ctx = good_ctx(is_risk_reducing=True, has_unknown_order_state=True)
    assert "DUPLICATE_ORDER" in RiskEngine(CFG).evaluate(ctx).violations
