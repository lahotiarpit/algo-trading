"""Single-instance guard using a Postgres advisory lock.

The lock lives as long as the connection: if the process dies, Postgres releases it, so a
crashed service never blocks its own restart.
"""
from __future__ import annotations


class AlreadyRunning(RuntimeError):
    pass


def acquire(conn, name: str) -> None:
    """Take the lock for ``name`` on ``conn`` or raise AlreadyRunning."""
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (f"algo-trading:{name}",))
        if not cur.fetchone()[0]:
            raise AlreadyRunning(f"another {name} is already running")
