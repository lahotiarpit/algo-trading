"""Deterministic risk engine (README §25, §26, §29).

Pure functions and plain data only: no I/O, no LLM. Every new-risk order must
pass ``RiskEngine.evaluate``. Anything uncertain fails closed.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import yaml


@dataclass(frozen=True)
class RiskConfig:
    capital_inr: float = 1_000_000
    risk_per_trade_pct: float = 0.5
    max_daily_loss_pct: float = 1.5
    max_strategy_loss_pct: float = 1.0
    max_open_positions: int = 5
    max_sector_exposure_pct: float = 30
    max_single_position_pct: float = 20
    max_total_exposure_pct: float = 100
    max_order_attempts: int = 3
    max_signal_age_minutes: float = 15
    max_slippage_pct: float = 0.15
    max_orders_per_minute: int = 10
    stale_data_seconds: float = 10
    require_manual_approval: bool = True

    @classmethod
    def from_yaml(cls, path: str | Path) -> "RiskConfig":
        data = yaml.safe_load(Path(path).read_text()) or {}
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)


# ---------------------------------------------------------------------------
# Position sizing
# ---------------------------------------------------------------------------
def position_size(
    cfg: RiskConfig,
    entry: float,
    stop: float,
    *,
    lot_size: int = 1,
    available_funds: float | None = None,
) -> int:
    """Quantity risking at most risk_per_trade_pct of capital, capped by
    max_single_position_pct and available funds, rounded down to lot size."""
    if entry <= 0 or stop <= 0:
        raise ValueError("entry and stop must be positive")
    risk_per_unit = abs(entry - stop)
    if risk_per_unit == 0:
        raise ValueError("stop must differ from entry")

    risk_budget = cfg.capital_inr * cfg.risk_per_trade_pct / 100
    qty = math.floor(risk_budget / risk_per_unit)

    max_notional = cfg.capital_inr * cfg.max_single_position_pct / 100
    qty = min(qty, math.floor(max_notional / entry))
    if available_funds is not None:
        qty = min(qty, math.floor(available_funds / entry))

    return max(0, (qty // lot_size) * lot_size)


# ---------------------------------------------------------------------------
# Time decay (README §26)
# ---------------------------------------------------------------------------
def decayed_score(original_score: float, age_minutes: float, decay_points_per_minute: float) -> float:
    return original_score - decay_points_per_minute * max(0.0, age_minutes)


# ---------------------------------------------------------------------------
# Pre-order evaluation
# ---------------------------------------------------------------------------
@dataclass
class OrderContext:
    """Everything the risk engine needs, gathered by the caller from live state."""
    now: datetime
    trading_enabled: bool
    broker_mode: str                 # "paper" | "live"
    expected_broker_mode: str
    market_open: bool
    last_tick_at: datetime | None
    candidate_generated_at: datetime
    candidate_expires_at: datetime | None
    direction: str                   # "LONG" | "SHORT"
    entry_price: float
    stop_price: float
    quantity: int
    instrument_token: int
    sector: str | None
    attempt_no: int
    reference_price: float           # latest market price
    entry_low: float | None = None
    entry_high: float | None = None
    has_existing_position: bool = False
    has_pending_order_same_instrument: bool = False
    has_unknown_order_state: bool = False
    positions_reconciled: bool = True
    broker_connected: bool = True
    database_available: bool = True
    daily_realised_pnl: float = 0.0
    daily_unrealised_pnl: float = 0.0
    strategy_pnl_today: float = 0.0
    open_positions: int = 0
    gross_exposure: float = 0.0
    sector_exposure: dict[str, float] = field(default_factory=dict)
    available_funds: float = 0.0
    orders_last_minute: int = 0
    manually_approved: bool = False
    is_risk_reducing: bool = False   # exits that reduce risk bypass entry-only checks
    # Positional candidates carry their own expiry (e.g. 5 sessions); when set, the signal-age
    # limit is that window instead of the intraday max_signal_age_minutes.
    max_signal_age_minutes: float | None = None
    # A buy-stop resting below its trigger: price may sit below entry_low; it must stay above the
    # stop and not above entry_high. entry_price should then be the WORST fill (entry_high).
    resting_stop: bool = False


@dataclass
class RiskDecision:
    approved: bool
    violations: list[str]

    def __bool__(self) -> bool:
        return self.approved


class RiskEngine:
    def __init__(self, cfg: RiskConfig) -> None:
        self.cfg = cfg

    def evaluate(self, ctx: OrderContext) -> RiskDecision:
        cfg = self.cfg
        v: list[str] = []
        notional = ctx.quantity * ctx.entry_price

        # Infrastructure kill switches apply even to exits only when they make the
        # order itself unsafe (e.g. unknown broker state could double-submit).
        if not ctx.broker_connected:
            v.append("BROKER_DISCONNECTED")
        if not ctx.database_available:
            v.append("DATABASE_UNAVAILABLE")
        if ctx.has_unknown_order_state:
            v.append("DUPLICATE_ORDER")
        if ctx.broker_mode != ctx.expected_broker_mode:
            v.append("BROKER_MODE_MISMATCH")
        if ctx.quantity <= 0:
            v.append("INVALID_QUANTITY")

        if ctx.is_risk_reducing:
            # Global kill switch stops new entries but permits risk-reducing exits.
            return RiskDecision(not v, v)

        # 1. Trading enabled
        if not ctx.trading_enabled:
            v.append("TRADING_DISABLED")
        # 3. Market session
        if not ctx.market_open:
            v.append("MARKET_CLOSED")
        # 4. Data freshness
        if ctx.last_tick_at is None or (ctx.now - ctx.last_tick_at).total_seconds() > cfg.stale_data_seconds:
            v.append("STALE_MARKET_DATA")
        # 5. Candidate not expired
        age_min = (ctx.now - ctx.candidate_generated_at).total_seconds() / 60
        age_limit = ctx.max_signal_age_minutes if ctx.max_signal_age_minutes is not None else cfg.max_signal_age_minutes
        if age_min > age_limit or (
            ctx.candidate_expires_at is not None and ctx.now >= ctx.candidate_expires_at
        ):
            v.append("SIGNAL_EXPIRED")
        if ctx.attempt_no > cfg.max_order_attempts:
            v.append("MAX_ATTEMPTS_EXCEEDED")
        # 6. Duplicate / conflicting position
        if ctx.has_existing_position or ctx.has_pending_order_same_instrument:
            v.append("DUPLICATE_ORDER")
        if not ctx.positions_reconciled:
            v.append("UNRECONCILED_POSITION")
        # 7. Loss limits
        daily_pnl = ctx.daily_realised_pnl + ctx.daily_unrealised_pnl
        if daily_pnl <= -cfg.capital_inr * cfg.max_daily_loss_pct / 100:
            v.append("MAX_DAILY_LOSS")
        if ctx.strategy_pnl_today <= -cfg.capital_inr * cfg.max_strategy_loss_pct / 100:
            v.append("MAX_STRATEGY_LOSS")
        # 8. Portfolio and sector exposure
        if ctx.open_positions >= cfg.max_open_positions:
            v.append("MAX_OPEN_POSITIONS")
        if notional > cfg.capital_inr * cfg.max_single_position_pct / 100:
            v.append("MAX_POSITION_SIZE")
        if ctx.gross_exposure + notional > cfg.capital_inr * cfg.max_total_exposure_pct / 100:
            v.append("MAX_TOTAL_EXPOSURE")
        if ctx.sector is None:
            v.append("UNKNOWN_SECTOR")
        elif ctx.sector_exposure.get(ctx.sector, 0.0) + notional > cfg.capital_inr * cfg.max_sector_exposure_pct / 100:
            v.append("MAX_SECTOR_EXPOSURE")
        # 9. Funds
        if notional > ctx.available_funds:
            v.append("INSUFFICIENT_FUNDS")
        # 10. Stop and size validity
        if ctx.direction == "LONG" and not ctx.stop_price < ctx.entry_price:
            v.append("INVALID_STOP")
        if ctx.direction == "SHORT" and not ctx.stop_price > ctx.entry_price:
            v.append("INVALID_STOP")
        if ctx.quantity * abs(ctx.entry_price - ctx.stop_price) > cfg.capital_inr * cfg.risk_per_trade_pct / 100 * 1.0001:
            v.append("RISK_PER_TRADE_EXCEEDED")
        # 11. Order rate and slippage / price deviation
        if ctx.orders_last_minute >= cfg.max_orders_per_minute:
            v.append("MAX_ORDER_RATE")
        if ctx.resting_stop:
            # Waiting for a breakout: fine below the trigger, but not at/below the stop
            # (setup broken) and not already above the most we'll pay.
            if not (ctx.stop_price < ctx.reference_price <= (ctx.entry_high or ctx.entry_price)):
                v.append("OUTSIDE_ENTRY_RANGE")
        else:
            if ctx.reference_price > 0:
                deviation_pct = abs(ctx.entry_price - ctx.reference_price) / ctx.reference_price * 100
                if deviation_pct > cfg.max_slippage_pct:
                    v.append("PRICE_DEVIATION")
            if ctx.entry_low is not None and ctx.entry_high is not None and not (
                ctx.entry_low <= ctx.reference_price <= ctx.entry_high
            ):
                v.append("OUTSIDE_ENTRY_RANGE")
        # 12. Manual approval
        if cfg.require_manual_approval and not ctx.manually_approved:
            v.append("MANUAL_APPROVAL_REQUIRED")

        v = list(dict.fromkeys(v))  # de-duplicate, keep order
        return RiskDecision(not v, v)
