"""NSE equity-delivery transaction costs, loaded from config/costs.yml."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from shared.utils.settings import ROOT


@dataclass(frozen=True)
class CostModel:
    brokerage_pct: float = 0.0
    brokerage_cap_inr: float = 0.0
    stt_pct: float = 0.1
    exchange_txn_pct: float = 0.00297
    sebi_pct: float = 0.0001
    stamp_duty_buy_pct: float = 0.015
    gst_pct: float = 18.0
    dp_charge_per_sell_inr: float = 15.93
    slippage_bps: float = 10.0
    max_adv_participation_pct: float = 2.0
    as_of: str = ""

    @classmethod
    def from_yaml(cls, path: Path = ROOT / "config" / "costs.yml") -> "CostModel":
        d = yaml.safe_load(path.read_text())
        return cls(**d["equity_delivery"], **d["execution"], as_of=str(d.get("as_of", "")))

    def charges(self, side: str, quantity: int, price: float) -> float:
        """Statutory + broker charges in INR for one fill (excludes slippage)."""
        turnover = quantity * price
        brokerage = turnover * self.brokerage_pct / 100
        if self.brokerage_cap_inr:
            brokerage = min(brokerage, self.brokerage_cap_inr)
        exchange = turnover * self.exchange_txn_pct / 100
        sebi = turnover * self.sebi_pct / 100
        gst = (brokerage + exchange + sebi) * self.gst_pct / 100
        stt = turnover * self.stt_pct / 100
        stamp = turnover * self.stamp_duty_buy_pct / 100 if side == "BUY" else 0.0
        dp = self.dp_charge_per_sell_inr if side == "SELL" else 0.0
        return brokerage + exchange + sebi + gst + stt + stamp + dp

    def slipped(self, side: str, price: float) -> float:
        """Execution price after adverse slippage."""
        adj = price * self.slippage_bps / 10_000
        return price + adj if side == "BUY" else price - adj
