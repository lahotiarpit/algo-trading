"""Volatility Contraction Pattern scanner, ``vcp_positional_v1`` (README §18).

An explicit, deterministic approximation, not chart interpretation:

Base      The highest high in the last ``lookback_bars`` sessions starts the base.
Pullbacks Swing highs (a high that is the max of +/- ``pivot_window`` bars) inside the base
          split it into pullbacks; each pullback's depth = (swing high - lowest low before
          the next swing high) / swing high. Pullbacks shallower than ``min_depth_pct`` are
          merged into their neighbours so small wiggles don't count as contractions.
Contractions  The trailing run of pullbacks whose depth gets strictly smaller each time.
Pivot     The high of the last contraction: the breakout level.

Eligibility (all must hold):
  close > SMA50, SMA50 > SMA150, SMA150 > SMA200, close <= 15% below 52-week high,
  >= ``min_contractions`` contractions, volume lower in the last contraction than the first,
  enough history, and no ERROR data-quality flags in the lookback.

Score out of 100, weights from config/strategies.yml:
  moving_average_structure 25, contraction_quality 25, relative_strength 20,
  volume_contraction 15, breakout_proximity 15.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field

import numpy as np
import pandas as pd

STRATEGY = "vcp_positional_v1"


@dataclass(frozen=True)
class VcpConfig:
    lookback_bars: int = 130
    pivot_window: int = 3
    min_depth_pct: float = 1.5
    min_base_bars: int = 15
    min_contractions: int = 2
    max_below_52w_high_pct: float = 15.0
    tight_depth_pct: float = 3.0       # last contraction this tight or tighter earns full tightness points
    loose_depth_pct: float = 15.0      # this loose or looser earns none
    max_open_gaps: int = 0             # MISSING_SESSIONS flags tolerated in the lookback
    weights: dict = field(default_factory=lambda: {
        "moving_average_structure": 25, "contraction_quality": 25, "relative_strength": 20,
        "volume_contraction": 15, "breakout_proximity": 15})

    @classmethod
    def from_strategy_yaml(cls, data: dict) -> "VcpConfig":
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        if "max_below_52w_high_pct" in data:
            known["max_below_52w_high_pct"] = float(data["max_below_52w_high_pct"])
        return cls(**known)

    def hash(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Contraction:
    start: int          # index (within the analysed window) of the swing high
    end: int            # index where the next contraction starts, or window end
    high: float
    low: float
    low_idx: int
    depth_pct: float
    avg_volume: float


# ---------------------------------------------------------------------------
# Contraction detection
# ---------------------------------------------------------------------------
def _swing_highs(high: np.ndarray, k: int) -> list[int]:
    """Confirmed swing highs: needs k bars AFTER it, so today's bar (e.g. a breakout day)
    can't become a pivot and turn its own high-low range into a fake contraction."""
    out = []
    for i in range(len(high) - k):
        lo, hi = max(0, i - k), min(len(high), i + k + 1)
        if high[i] == high[lo:hi].max() and (not out or high[i] != high[out[-1]] or i - out[-1] > k):
            out.append(i)
    return out


def _build(highs: list[int], high, low, vol) -> list[Contraction]:
    out = []
    for j, s in enumerate(highs):
        e = highs[j + 1] if j + 1 < len(highs) else len(high)
        seg = slice(s, e)
        li = s + int(np.argmin(low[seg]))
        depth = (high[s] - low[li]) / high[s] * 100
        out.append(Contraction(s, e, float(high[s]), float(low[li]), li, float(depth), float(np.mean(vol[seg]))))
    return out


def find_contractions(high, low, volume, cfg: VcpConfig) -> list[Contraction]:
    high, low, vol = (np.asarray(x, dtype=float)[-cfg.lookback_bars:] for x in (high, low, volume))
    if len(high) < cfg.min_base_bars:
        return []
    base = int(np.argmax(high))
    if len(high) - base < cfg.min_base_bars:
        return []  # at or near new highs: no base to contract in yet
    h, l, v = high[base:], low[base:], vol[base:]
    pivots = [0] + [i for i in _swing_highs(h, cfg.pivot_window) if i > 0]

    # Merge shallow pullbacks: drop the lower of the two swing highs around each one.
    while True:
        cons = _build(pivots, h, l, v)
        shallow = [j for j, c in enumerate(cons[:-1]) if c.depth_pct < cfg.min_depth_pct]
        if not shallow:
            break
        a, b = pivots[shallow[0]], pivots[shallow[0] + 1]
        # The base (index 0) is the window's highest high, so it is never the one dropped.
        pivots.remove(b if h[b] <= h[a] else a)
    cons = _build(pivots, h, l, v)
    # A trailing "pullback" that's barely started is just today's bar near the high.
    if len(cons) > 1 and cons[-1].depth_pct < cfg.min_depth_pct:
        cons = cons[:-1]
    offset = len(high) - len(h)
    return [Contraction(c.start + offset, c.end + offset, c.high, c.low, c.low_idx + offset,
                        c.depth_pct, c.avg_volume) for c in cons]


def contracting_run(cons: list[Contraction]) -> list[Contraction]:
    """Trailing run of contractions, each strictly shallower than the one before."""
    if not cons:
        return []
    run = [cons[-1]]
    for c in reversed(cons[:-1]):
        if c.depth_pct > run[0].depth_pct:
            run.insert(0, c)
        else:
            break
    return run


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------
def _lin(x: float, full_at: float, zero_at: float) -> float:
    """1.0 at ``full_at``, 0.0 at ``zero_at``, linear between, clamped."""
    if full_at == zero_at:
        return 1.0 if x == full_at else 0.0
    t = (x - zero_at) / (full_at - zero_at)
    return float(min(1.0, max(0.0, t)))


def score_instrument(feats: pd.Series, daily: pd.DataFrame, rs_percentile: float | None,
                     cfg: VcpConfig, error_flags: list[str], bars: int) -> dict:
    """Score one instrument on the last row of its features. Returns a scan_result dict."""
    w = cfg.weights
    f = {k: (None if pd.isna(v) else float(v)) for k, v in feats.items()}
    failed: list[str] = []

    if bars < 252 or f["sma200"] is None or f["high_52w"] is None:
        failed.append("INSUFFICIENT_HISTORY")
    if error_flags:
        failed.append("DATA_QUALITY")

    close, s50, s150, s200 = f["close"], f["sma50"], f["sma150"], f["sma200"]
    ma_checks = {
        "close_above_sma50": s50 is not None and close > s50,
        "sma50_above_sma150": s50 is not None and s150 is not None and s50 > s150,
        "sma150_above_sma200": s150 is not None and s200 is not None and s150 > s200,
        "close_above_sma150": s150 is not None and close > s150,
        "sma200_rising": (f["sma200_slope_21d_pct"] or 0) > 0,
    }
    for rule in ("close_above_sma50", "sma50_above_sma150", "sma150_above_sma200"):
        if not ma_checks[rule]:
            failed.append(rule.upper())
    if f["pct_below_52w_high"] is None or f["pct_below_52w_high"] > cfg.max_below_52w_high_pct:
        failed.append("TOO_FAR_FROM_52W_HIGH")
    ma_score = w["moving_average_structure"] * sum(ma_checks.values()) / len(ma_checks)

    cons = find_contractions(daily["high"].values, daily["low"].values, daily["volume"].values, cfg)
    run = contracting_run(cons)
    n = len(run)
    if n < cfg.min_contractions:
        failed.append("TOO_FEW_CONTRACTIONS")
    last_depth = run[-1].depth_pct if run else None
    count_part = min(n, 4) / 4 if n >= cfg.min_contractions else 0.0
    tight_part = _lin(last_depth, cfg.tight_depth_pct, cfg.loose_depth_pct) if last_depth is not None and n else 0.0
    contraction_score = w["contraction_quality"] * (0.6 * count_part + 0.4 * tight_part) if n >= 1 else 0.0

    vol_ratio = (run[-1].avg_volume / run[0].avg_volume) if n >= 2 and run[0].avg_volume > 0 else None
    if n >= 2 and (vol_ratio is None or vol_ratio >= 1.0):
        failed.append("VOLUME_NOT_CONTRACTING")
    volume_score = w["volume_contraction"] * _lin(vol_ratio, 0.5, 1.0) if vol_ratio is not None else 0.0

    rs_score = w["relative_strength"] * rs_percentile if rs_percentile is not None else 0.0

    pivot = run[-1].high if run else None
    dist = (pivot / close - 1) * 100 if pivot else None   # >0: below pivot, <0: already above it
    if dist is None:
        prox = 0.0
    elif dist >= 0:
        prox = _lin(dist, 2.0, 10.0)         # within 2% below the pivot is ideal
    else:
        prox = 1.0 if dist >= -3.0 else 0.33  # broke out; more than 3% above is extended
    breakout_score = w["breakout_proximity"] * prox

    total = ma_score + contraction_score + rs_score + volume_score + breakout_score
    r = lambda x, d=2: None if x is None else round(float(x), d)  # noqa: E731
    return {
        "eligible": not failed,
        "score": round(total, 2),
        "failed_rules": failed,
        "components": {
            "trend_score": r(ma_score), "contraction_score": r(contraction_score),
            "relative_strength_score": r(rs_score), "volume_score": r(volume_score),
            "breakout_score": r(breakout_score),
            "ma_checks": ma_checks,
            "contractions": [{"high": r(c.high), "low": r(c.low), "depth_pct": r(c.depth_pct),
                              "bars": c.end - c.start,
                              "start": str(daily.index[-min(len(daily), cfg.lookback_bars):][c.start])}
                             for c in run],
            "contraction_count": n,
            "last_contraction_low": r(run[-1].low) if run else None,
            "pivot_price": r(pivot),
            "breakout_distance_pct": r(dist),
            "volume_ratio_last_vs_first": r(vol_ratio, 3),
            "rs_percentile": r(rs_percentile, 3),
            "close": r(close), "pct_below_52w_high": r(f["pct_below_52w_high"]),
            "rsi14": r(f["rsi14"]), "atr14_pct": r(f["atr14_pct"]), "adx14": r(f["adx14"]),
            "relative_volume": r(f["relative_volume"]),
            "data_quality_errors": error_flags,
        },
    }
