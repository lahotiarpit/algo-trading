"""Explicit execution states and allowed transitions (README §27).

Two machines:
  candidate  the trade idea's lifecycle, PROPOSED .. CLOSED (trade_candidate.status)
  order      one broker order's lifecycle (broker_order.state)

Anything not listed is illegal and raises. UNKNOWN / BROKER_TIMEOUT are only left by
the reconciler, after asking the broker what really happened.
"""
from __future__ import annotations

import json

TERMINAL_CANDIDATE = {"CLOSED", "REJECTED", "CANCELLED", "EXPIRED"}
TERMINAL_ORDER = {"FILLED", "REJECTED", "CANCELLED"}

CANDIDATE_TRANSITIONS: dict[str, set[str]] = {
    "PROPOSED": {"RISK_APPROVED", "REJECTED", "EXPIRED"},
    "RISK_APPROVED": {"MANUALLY_APPROVED", "ORDER_REQUESTED", "REJECTED", "EXPIRED", "CANCELLED"},
    "MANUALLY_APPROVED": {"ORDER_REQUESTED", "REJECTED", "EXPIRED", "CANCELLED"},
    "ORDER_REQUESTED": {"OPEN", "REJECTED", "BROKER_TIMEOUT", "UNKNOWN"},
    "OPEN": {"PARTIALLY_FILLED", "FILLED", "CANCELLED", "EXPIRED", "REJECTED", "UNKNOWN"},
    "PARTIALLY_FILLED": {"PARTIALLY_FILLED", "FILLED", "POSITION_OPEN", "UNKNOWN"},
    "FILLED": {"POSITION_OPEN"},
    "POSITION_OPEN": {"EXIT_REQUESTED"},
    "EXIT_REQUESTED": {"CLOSED", "POSITION_OPEN", "UNKNOWN"},
    # Uncertain outcomes: resolved only by reconciliation against the broker.
    "BROKER_TIMEOUT": {"OPEN", "PARTIALLY_FILLED", "FILLED", "REJECTED", "CANCELLED", "UNKNOWN"},
    "UNKNOWN": {"OPEN", "PARTIALLY_FILLED", "FILLED", "REJECTED", "CANCELLED", "POSITION_OPEN", "CLOSED"},
}

ORDER_TRANSITIONS: dict[str, set[str]] = {
    "ORDER_REQUESTED": {"OPEN", "PARTIALLY_FILLED", "FILLED", "REJECTED", "UNKNOWN"},
    "OPEN": {"PARTIALLY_FILLED", "FILLED", "CANCELLED", "REJECTED", "UNKNOWN"},
    "PARTIALLY_FILLED": {"PARTIALLY_FILLED", "FILLED", "CANCELLED", "UNKNOWN"},
    "UNKNOWN": {"OPEN", "PARTIALLY_FILLED", "FILLED", "REJECTED", "CANCELLED"},
}

# Order states that mean "the broker may still act on this": never submit another order
# for the same instrument while one of these exists.
LIVE_ORDER_STATES = {"ORDER_REQUESTED", "OPEN", "PARTIALLY_FILLED", "UNKNOWN"}


class IllegalTransition(RuntimeError):
    pass


def check(entity: str, current: str, new: str) -> None:
    table = CANDIDATE_TRANSITIONS if entity == "candidate" else ORDER_TRANSITIONS
    if new not in table.get(current, set()):
        raise IllegalTransition(f"{entity}: {current} -> {new} is not allowed")


def transition(cur, entity: str, entity_id: int, new: str, actor: str, detail: dict | None = None,
               expected: str | None = None) -> str:
    """Move a candidate/order to ``new`` inside the caller's transaction, with an audit row.

    Locks the row (SELECT ... FOR UPDATE) so two processes can't move it concurrently.
    ``expected``: optionally assert the current state first.
    """
    table, col = ("trade_candidate", "status") if entity == "candidate" else ("broker_order", "state")
    cur.execute(f"SELECT {col} FROM {table} WHERE id = %s FOR UPDATE", (entity_id,))
    row = cur.fetchone()
    if row is None:
        raise KeyError(f"{entity} {entity_id} not found")
    current = row[0]
    if expected is not None and current != expected:
        raise IllegalTransition(f"{entity} {entity_id} is {current}, expected {expected}")
    check(entity, current, new)
    extra = ", updated_at = NOW()" if entity == "order" else ""
    cur.execute(f"UPDATE {table} SET {col} = %s{extra} WHERE id = %s", (new, entity_id))
    cur.execute("INSERT INTO order_event (entity, entity_id, from_state, to_state, actor, detail) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (entity, entity_id, current, new, actor, json.dumps(detail or {}, default=str)))
    return current
