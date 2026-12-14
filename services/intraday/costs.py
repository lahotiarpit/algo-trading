"""Charges for intraday NIFTY futures trades (rates from config/intraday.yml, which you must verify)."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FuturesCosts:
    brokerage_pct: float = 0.03
    brokerage_cap_inr: float = 20.0
    stt_sell_pct: float = 0.02
    exchange_txn_pct: float = 0.00173
    sebi_pct: float = 0.0001
    stamp_duty_buy_pct: float = 0.002
    gst_pct: float = 18.0

    @classmethod
    def from_dict(cls, d: dict) -> "FuturesCosts":
        return cls(**{k: float(v) for k, v in d.items() if k in cls.__dataclass_fields__})

    def charges(self, price: float, qty: int, is_buy: bool) -> float:
        """All charges for one executed order (one side), in INR."""
        turnover = abs(price * qty)
        brokerage = min(turnover * self.brokerage_pct / 100, self.brokerage_cap_inr)
        exchange = turnover * self.exchange_txn_pct / 100
        sebi = turnover * self.sebi_pct / 100
        stt = 0.0 if is_buy else turnover * self.stt_sell_pct / 100
        stamp = turnover * self.stamp_duty_buy_pct / 100 if is_buy else 0.0
        gst = (brokerage + exchange + sebi) * self.gst_pct / 100
        return brokerage + exchange + sebi + stt + stamp + gst
