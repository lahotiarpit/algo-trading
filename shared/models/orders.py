"""Order domain models shared by PaperBroker, ZerodhaBroker, risk engine and execution."""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    SL = "SL"        # stop-limit
    SL_M = "SL-M"    # stop-market


class OrderState(str, Enum):
    """Execution state machine states (README §27)."""
    PROPOSED = "PROPOSED"
    RISK_APPROVED = "RISK_APPROVED"
    MANUALLY_APPROVED = "MANUALLY_APPROVED"
    ORDER_REQUESTED = "ORDER_REQUESTED"
    OPEN = "OPEN"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    POSITION_OPEN = "POSITION_OPEN"
    EXIT_REQUESTED = "EXIT_REQUESTED"
    CLOSED = "CLOSED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    BROKER_TIMEOUT = "BROKER_TIMEOUT"
    UNKNOWN = "UNKNOWN"


TERMINAL_STATES = {OrderState.FILLED, OrderState.REJECTED, OrderState.CANCELLED, OrderState.EXPIRED}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class OrderRequest:
    instrument_token: int
    side: Side
    quantity: int
    order_type: OrderType = OrderType.LIMIT
    limit_price: float | None = None
    trigger_price: float | None = None
    client_order_id: str = field(default_factory=lambda: str(uuid.uuid4()))

    def __post_init__(self) -> None:
        if self.quantity <= 0:
            raise ValueError("quantity must be positive")
        if self.order_type in (OrderType.LIMIT, OrderType.SL) and self.limit_price is None:
            raise ValueError(f"{self.order_type.value} order requires limit_price")
        if self.order_type in (OrderType.SL, OrderType.SL_M) and self.trigger_price is None:
            raise ValueError(f"{self.order_type.value} order requires trigger_price")


@dataclass
class Fill:
    order_id: str
    fill_id: str
    quantity: int
    price: float
    fees: float
    filled_at: datetime = field(default_factory=utcnow)


@dataclass
class Order:
    order_id: str
    request: OrderRequest
    state: OrderState
    filled_quantity: int = 0
    average_price: float = 0.0
    reject_reason: str | None = None
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)
    fills: list[Fill] = field(default_factory=list)

    @property
    def remaining(self) -> int:
        return self.request.quantity - self.filled_quantity


@dataclass
class Position:
    instrument_token: int
    quantity: int = 0
    average_price: float = 0.0
    realised_pnl: float = 0.0
