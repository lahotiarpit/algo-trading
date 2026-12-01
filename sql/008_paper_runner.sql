-- Paper runner support (README §28, §30). Idempotent.

-- Link each fill to our order row (broker order ids can change when a paper order is
-- re-placed after a restart; our id never does).
ALTER TABLE execution_fill ADD COLUMN IF NOT EXISTS order_id BIGINT REFERENCES broker_order(id);
CREATE INDEX IF NOT EXISTS ix_execution_fill_order ON execution_fill(order_id);

-- Exit decided after the close, executed at the next session's open.
ALTER TABLE trade_candidate ADD COLUMN IF NOT EXISTS pending_exit_reason VARCHAR(60);

-- Liveness of long-running services, for monitoring.
CREATE TABLE IF NOT EXISTS service_heartbeat (
    service VARCHAR(60) PRIMARY KEY,
    at TIMESTAMPTZ NOT NULL,
    detail JSONB
);
