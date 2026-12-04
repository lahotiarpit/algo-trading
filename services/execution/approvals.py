"""Manual approval of trade candidates, shared by the CLI and the Telegram bot.

Approving only marks a candidate MANUALLY_APPROVED. Orders are placed by the paper runner,
which re-runs every risk check, kill switch and the stop check at that moment.
"""
from __future__ import annotations

from services.execution.state_machine import IllegalTransition, transition


def decide(conn, cid: int, approve: bool, by: str, reason: str | None = None) -> tuple[bool, str]:
    """Approve or reject a RISK_APPROVED candidate. Returns (changed, message)."""
    to = "MANUALLY_APPROVED" if approve else "REJECTED"
    if not approve and not (reason or "").strip():
        return False, "A reason is required to reject."
    try:
        with conn.transaction(), conn.cursor() as cur:
            transition(cur, "candidate", cid, to, by, {"reason": reason} if reason else None,
                       expected="RISK_APPROVED")
    except KeyError:
        return False, f"Candidate {cid} not found."
    except IllegalTransition as exc:
        return False, f"Not changed: {exc}."
    return True, f"Candidate {cid} -> {to} (by {by})"


def awaiting(conn) -> list[dict]:
    """Candidates waiting for a decision or still working, best first."""
    with conn.cursor() as cur:
        cur.execute("""SELECT c.id, i.tradingsymbol, c.status, c.score, c.entry_low, c.entry_high, c.stop_price,
                              c.quantity, c.expires_at
                       FROM trade_candidate c JOIN instrument i USING (instrument_token)
                       WHERE c.status NOT IN ('CLOSED', 'REJECTED', 'CANCELLED', 'EXPIRED')
                       ORDER BY c.status, c.score DESC""")
        keys = ["id", "symbol", "status", "score", "entry_low", "entry_high", "stop", "qty", "expires_at"]
        return [dict(zip(keys, r)) for r in cur.fetchall()]
