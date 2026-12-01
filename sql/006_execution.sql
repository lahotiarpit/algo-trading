-- Execution state machine, audit trail and kill switches (README §27, §29). Idempotent.

-- Every state change of a candidate or order, with who/what caused it. Append-only.
CREATE TABLE IF NOT EXISTS order_event (
    id BIGSERIAL PRIMARY KEY,
    event_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    entity VARCHAR(20) NOT NULL CHECK (entity IN ('candidate', 'order')),
    entity_id BIGINT NOT NULL,
    from_state VARCHAR(40),
    to_state VARCHAR(40) NOT NULL,
    actor VARCHAR(100) NOT NULL,          -- e.g. risk_engine, user:<name>, broker, reconciler
    detail JSONB
);
CREATE INDEX IF NOT EXISTS ix_order_event_entity ON order_event(entity, entity_id, event_at);

-- Kill switches. A row with active = TRUE blocks new entries. Rows are never deleted;
-- clearing a switch sets active = FALSE and records who cleared it.
CREATE TABLE IF NOT EXISTS kill_switch (
    name VARCHAR(60) PRIMARY KEY,
    active BOOLEAN NOT NULL,
    reason TEXT,
    set_by VARCHAR(100) NOT NULL,
    set_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Trading starts disabled. Only a person clears this.
INSERT INTO kill_switch (name, active, reason, set_by)
VALUES ('GLOBAL', TRUE, 'initial state: trading disabled until explicitly enabled', 'migration')
ON CONFLICT (name) DO NOTHING;

-- Link candidates to the scan that produced them, and make candidate creation idempotent.
ALTER TABLE trade_candidate ADD COLUMN IF NOT EXISTS scan_date DATE;
ALTER TABLE trade_candidate ADD COLUMN IF NOT EXISTS quantity INTEGER;
ALTER TABLE trade_candidate ADD COLUMN IF NOT EXISTS risk_violations JSONB;
CREATE UNIQUE INDEX IF NOT EXISTS ux_trade_candidate_scan
ON trade_candidate(strategy, scan_date, instrument_token) WHERE scan_date IS NOT NULL;

ALTER TABLE broker_order ADD COLUMN IF NOT EXISTS average_price NUMERIC(18,6);
ALTER TABLE broker_order ADD COLUMN IF NOT EXISTS purpose VARCHAR(10) NOT NULL DEFAULT 'ENTRY'
    CHECK (purpose IN ('ENTRY', 'EXIT'));
CREATE INDEX IF NOT EXISTS ix_broker_order_state ON broker_order(state);
