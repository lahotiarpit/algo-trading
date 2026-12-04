"""Turn a day's scan results into trade candidates (README §20, §25, §26).

Each eligible scan row with score >= min_score becomes a LONG candidate:
  entry_low   = pivot (buy-stop trigger)
  entry_high  = pivot * (1 + max_chase_pct)  (limit: never chase beyond this)
  stop        = last contraction low
  expires_at  = close of the session ``entry_validity_days`` after the scan
It is then pre-checked (stop distance, sector, size) and moved to RISK_APPROVED with a
quantity, or REJECTED with reasons. The full live check runs again at submission.
Creating candidates is idempotent per (strategy, scan_date, instrument).
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import numpy as np

from services.backtester.strategy import StrategyParams
from services.execution.state_machine import TERMINAL_CANDIDATE, transition
from services.risk_engine.risk import RiskConfig, position_size
from services.scanner.vcp import STRATEGY

IST = ZoneInfo("Asia/Kolkata")
CLOSE = time(15, 30)


def session_close(d: date, sessions_after: int = 0) -> datetime:
    """IST close of the weekday ``sessions_after`` sessions after ``d`` (holidays not modelled)."""
    target = np.busday_offset(np.datetime64(d), sessions_after, roll="forward")
    return datetime.combine(target.astype(date), CLOSE, tzinfo=IST)


def create_from_scan(conn, scan_date: date, params: StrategyParams, risk: RiskConfig, equity: float,
                     actor: str = "candidate_builder") -> dict:
    if not conn.autocommit:
        conn.commit()
        conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("""SELECT s.instrument_token, s.score, s.components, i.sector, i.tradingsymbol
                       FROM scan_result s JOIN instrument i USING (instrument_token)
                       WHERE s.scan_date = %s AND s.strategy = %s AND s.eligible AND s.score >= %s
                       ORDER BY s.score DESC""", (scan_date, STRATEGY, params.min_score))
        rows = cur.fetchall()
        # Already in play: held, or planned/ordered and still valid after this scan's close. A plan that
        # expired at this close hasn't been marked EXPIRED yet, and must not hide a fresh setup.
        cur.execute("""SELECT instrument_token FROM position WHERE broker_mode = 'paper' AND quantity <> 0
                       UNION SELECT instrument_token FROM trade_candidate
                       WHERE status <> ALL(%s) AND NOT (status = ANY(%s) AND expires_at <= %s)""",
                    (list(TERMINAL_CANDIDATE), ["PROPOSED", "RISK_APPROVED", "MANUALLY_APPROVED", "OPEN"],
                     session_close(scan_date)))
        busy = {t for (t,) in cur.fetchall()}
    sized_risk = replace(risk, capital_inr=equity)
    stats = {"scan_date": str(scan_date), "considered": len(rows), "created": 0, "approved": [], "rejected": {},
             "already_active": [r[4] for r in rows if r[0] in busy]}
    rows = [r for r in rows if r[0] not in busy]
    for token, score, comp, sector, symbol in rows:
        pivot, stop = comp.get("pivot_price"), comp.get("last_contraction_low")
        reasons = []
        if not pivot or not stop or stop >= pivot:
            reasons.append("NO_VALID_STOP")
        elif (pivot - stop) / pivot * 100 > params.max_stop_pct:
            reasons.append(f"STOP_TOO_WIDE>{params.max_stop_pct}%")
        if sector is None:
            reasons.append("UNKNOWN_SECTOR")
        entry_high = round(pivot * (1 + params.max_chase_pct / 100), 2) if pivot else None
        # Size at the worst allowed fill so the 0.5% risk budget holds even when chasing.
        qty = position_size(sized_risk, entry_high, stop) if not reasons else 0
        if not reasons and qty <= 0:
            reasons.append("SIZE_ZERO")
        rationale = {"scan_date": str(scan_date), "score": float(score), "components": comp,
                     "params": {"max_chase_pct": params.max_chase_pct, "max_stop_pct": params.max_stop_pct,
                                "entry_validity_days": params.entry_validity_days}}
        with conn.transaction(), conn.cursor() as cur:
            cur.execute("""INSERT INTO trade_candidate (instrument_token, strategy, generated_at, direction, score,
                             entry_low, entry_high, stop_price, expires_at, rationale, status, scan_date,
                             max_attempts)
                           VALUES (%s, %s, %s, 'LONG', %s, %s, %s, %s, %s, %s, 'PROPOSED', %s, %s)
                           ON CONFLICT (strategy, scan_date, instrument_token) WHERE scan_date IS NOT NULL
                           DO NOTHING RETURNING id""",
                        (token, STRATEGY, session_close(scan_date), score, pivot, entry_high, stop,
                         session_close(scan_date, params.entry_validity_days), json.dumps(rationale, default=str),
                         scan_date, risk.max_order_attempts))
            got = cur.fetchone()
            if not got:
                continue  # already created for this scan
            cid = got[0]
            stats["created"] += 1
            cur.execute("INSERT INTO order_event (entity, entity_id, from_state, to_state, actor) "
                        "VALUES ('candidate', %s, NULL, 'PROPOSED', %s)", (cid, actor))
            if reasons:
                cur.execute("UPDATE trade_candidate SET risk_violations = %s WHERE id = %s", (json.dumps(reasons), cid))
                transition(cur, "candidate", cid, "REJECTED", "risk_engine", {"violations": reasons})
                stats["rejected"][symbol] = reasons
            else:
                cur.execute("UPDATE trade_candidate SET quantity = %s WHERE id = %s", (qty, cid))
                transition(cur, "candidate", cid, "RISK_APPROVED", "risk_engine",
                           {"quantity": qty, "worst_case_risk_inr": round(qty * (entry_high - stop), 2)})
                stats["approved"].append(symbol)
    return stats
