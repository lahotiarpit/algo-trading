"""Broker and market-data interfaces (README §10).

PaperBroker and ZerodhaBroker implement the same Broker contract so that
strategies, the risk engine and the execution state machine never need to
know which one they are talking to.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from shared.models.orders import Order, OrderRequest, Position


class Broker(ABC):
    mode: str  # "paper" or "live"

    @abstractmethod
    def place_order(self, request: OrderRequest) -> Order: ...

    @abstractmethod
    def modify_order(self, order_id: str, request: OrderRequest) -> Order: ...

    @abstractmethod
    def cancel_order(self, order_id: str) -> Order: ...

    @abstractmethod
    def get_orders(self) -> list[Order]: ...

    @abstractmethod
    def get_positions(self) -> dict[int, Position]: ...

    @abstractmethod
    def get_margins(self) -> dict[str, float]: ...


class MarketDataProvider(ABC):
    @abstractmethod
    def subscribe(self, instrument_tokens: list[int], mode: str = "quote") -> None: ...

    @abstractmethod
    def get_historical(self, instrument_token: int, start: datetime, end: datetime, interval: str): ...
