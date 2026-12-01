"""PaperBroker (README §28): conservative simulated execution.

Orders are matched against prices pushed via ``on_price()``. Fills always
pay half the spread plus slippage, so paper results err on the pessimistic
side. Partial fills, rejections and transaction charges are supported.
"""
from __future__ import annotations

import random
import uuid
from dataclasses import dataclass, replace

from shared.broker.base import Broker
from shared.models.orders import (
    TERMINAL_STATES, Fill, Order, OrderRequest, OrderState, OrderType, Position, Side, utcnow,
)


@dataclass
class PaperConfig:
    starting_cash: float = 1_000_000.0
    spread_bps: float = 5.0          # full bid/ask spread assumed, in basis points
    slippage_bps: float = 5.0        # extra adverse slippage, in basis points
    partial_fill_prob: float = 0.0   # chance a fill only takes part of the remaining quantity
    reject_prob: float = 0.0         # chance an order is rejected on submission
    charges_pct: float = 0.03        # approximate brokerage + statutory charges, % of turnover
    seed: int | None = 42


class PaperBroker(Broker):
    mode = "paper"

    def __init__(self, config: PaperConfig | None = None) -> None:
        self.cfg = config or PaperConfig()
        self._rng = random.Random(self.cfg.seed)
        self._orders: dict[str, Order] = {}
        self._by_client_id: dict[str, str] = {}
        self._positions: dict[int, Position] = {}
        self._last_price: dict[int, float] = {}
        self.cash = self.cfg.starting_cash
        self.total_fees = 0.0

    # ---- Broker contract -------------------------------------------------
    def place_order(self, request: OrderRequest) -> Order:
        # Idempotency: the same client_order_id never creates a second order.
        if request.client_order_id in self._by_client_id:
            return self._orders[self._by_client_id[request.client_order_id]]

        order = Order(order_id=f"PAPER-{uuid.uuid4().hex[:12]}", request=request, state=OrderState.OPEN)
        self._orders[order.order_id] = order
        self._by_client_id[request.client_order_id] = order.order_id

        if self._rng.random() < self.cfg.reject_prob:
            self._set_state(order, OrderState.REJECTED, "simulated broker rejection")
            return order

        last = self._last_price.get(request.instrument_token)
        if last is not None:
            self._try_match(order, last)
        return order

    def modify_order(self, order_id: str, request: OrderRequest) -> Order:
        order = self._get(order_id)
        if order.state in TERMINAL_STATES:
            raise ValueError(f"cannot modify order in state {order.state.value}")
        if request.quantity < order.filled_quantity:
            raise ValueError("new quantity is below already-filled quantity")
        order.request = replace(request, client_order_id=order.request.client_order_id)
        order.updated_at = utcnow()
        last = self._last_price.get(request.instrument_token)
        if last is not None:
            self._try_match(order, last)
        return order

    def cancel_order(self, order_id: str) -> Order:
        order = self._get(order_id)
        if order.state not in TERMINAL_STATES:
            self._set_state(order, OrderState.CANCELLED)
        return order

    def get_orders(self) -> list[Order]:
        return list(self._orders.values())

    def get_positions(self) -> dict[int, Position]:
        return {k: v for k, v in self._positions.items() if v.quantity != 0}

    def get_margins(self) -> dict[str, float]:
        return {"cash": self.cash, "available": self.cash, "fees_paid": self.total_fees}

    def restore(self, cash: float, positions: dict[int, tuple[int, float, float]]) -> None:
        """Rehydrate after a restart from persisted state: {token: (qty, avg_price, realised_pnl)}.
        Open orders are re-submitted by the execution engine with their original client ids."""
        self.cash = float(cash)
        self._positions = {t: Position(t, q, a, r) for t, (q, a, r) in positions.items()}

    # ---- Simulation hooks ------------------------------------------------
    def on_price(self, instrument_token: int, price: float) -> list[Fill]:
        """Feed a new market price; matches any open orders for this instrument."""
        self._last_price[instrument_token] = price
        fills: list[Fill] = []
        for order in list(self._orders.values()):
            if order.request.instrument_token == instrument_token and order.state in (
                OrderState.OPEN, OrderState.PARTIALLY_FILLED
            ):
                fills.extend(self._try_match(order, price))
        return fills

    def mark_to_market(self) -> float:
        """Unrealised P&L across open positions at last known prices."""
        total = 0.0
        for token, pos in self._positions.items():
            if pos.quantity and token in self._last_price:
                total += (self._last_price[token] - pos.average_price) * pos.quantity
        return total

    # ---- Internals -------------------------------------------------------
    def _get(self, order_id: str) -> Order:
        if order_id not in self._orders:
            raise KeyError(f"unknown order {order_id}")
        return self._orders[order_id]

    def _set_state(self, order: Order, state: OrderState, reason: str | None = None) -> None:
        order.state = state
        order.reject_reason = reason
        order.updated_at = utcnow()

    def _execution_price(self, side: Side, mid: float) -> float:
        adverse = mid * (self.cfg.spread_bps / 2 + self.cfg.slippage_bps) / 10_000
        return mid + adverse if side is Side.BUY else mid - adverse

    def _is_marketable(self, req: OrderRequest, price: float) -> bool:
        buy = req.side is Side.BUY
        if req.order_type in (OrderType.SL, OrderType.SL_M):
            triggered = price >= req.trigger_price if buy else price <= req.trigger_price
            if not triggered:
                return False
            if req.order_type is OrderType.SL_M:
                return True
        if req.order_type is OrderType.MARKET:
            return True
        # LIMIT, or SL after trigger: limit price must be reachable after costs
        exec_px = self._execution_price(req.side, price)
        return exec_px <= req.limit_price if buy else exec_px >= req.limit_price

    def _try_match(self, order: Order, price: float) -> list[Fill]:
        req = order.request
        if order.remaining <= 0 or not self._is_marketable(req, price):
            return []

        qty = order.remaining
        if qty > 1 and self._rng.random() < self.cfg.partial_fill_prob:
            qty = self._rng.randint(1, qty - 1)

        exec_px = self._execution_price(req.side, price)
        if req.order_type in (OrderType.LIMIT, OrderType.SL):
            exec_px = min(exec_px, req.limit_price) if req.side is Side.BUY else max(exec_px, req.limit_price)

        fees = abs(qty * exec_px) * self.cfg.charges_pct / 100
        fill = Fill(order_id=order.order_id, fill_id=uuid.uuid4().hex[:12], quantity=qty, price=exec_px, fees=fees)

        prev_qty = order.filled_quantity
        order.filled_quantity += qty
        order.average_price = (order.average_price * prev_qty + exec_px * qty) / order.filled_quantity
        order.fills.append(fill)
        self._set_state(order, OrderState.FILLED if order.remaining == 0 else OrderState.PARTIALLY_FILLED)
        self._apply_fill(req.instrument_token, req.side, qty, exec_px, fees)
        return [fill]

    def _apply_fill(self, token: int, side: Side, qty: int, price: float, fees: float) -> None:
        pos = self._positions.setdefault(token, Position(instrument_token=token))
        signed = qty if side is Side.BUY else -qty
        self.cash -= signed * price + fees
        self.total_fees += fees
        pos.realised_pnl -= fees

        if pos.quantity == 0 or (pos.quantity > 0) == (signed > 0):
            # opening or adding in the same direction
            new_qty = pos.quantity + signed
            pos.average_price = (pos.average_price * abs(pos.quantity) + price * qty) / abs(new_qty)
            pos.quantity = new_qty
            return

        # reducing / closing / flipping
        closing = min(abs(signed), abs(pos.quantity))
        direction = 1 if pos.quantity > 0 else -1
        pos.realised_pnl += (price - pos.average_price) * closing * direction
        pos.quantity += signed
        if pos.quantity == 0:
            pos.average_price = 0.0
        elif (pos.quantity > 0) != (direction > 0):
            pos.average_price = price  # flipped: remainder opened at this price
