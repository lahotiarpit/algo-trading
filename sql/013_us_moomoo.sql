-- US paper account executed in the Moomoo PAPER account (services.us.moomoo_broker). Idempotent.
ALTER TABLE us_position ADD COLUMN IF NOT EXISTS broker VARCHAR(10) NOT NULL DEFAULT 'sim'
    CHECK (broker IN ('sim', 'moomoo'));
-- A position moved from the simulation to Moomoo keeps its candidate: one OPEN position per candidate.
ALTER TABLE us_position DROP CONSTRAINT IF EXISTS us_position_candidate_id_key;
CREATE UNIQUE INDEX IF NOT EXISTS ux_us_position_candidate_open ON us_position(candidate_id) WHERE exit_date IS NULL;
CREATE TABLE IF NOT EXISTS us_broker_order (
    id BIGSERIAL PRIMARY KEY,
    purpose VARCHAR(10) NOT NULL CHECK (purpose IN ('ENTRY', 'STOP', 'EXIT', 'MOVE')),
    candidate_id BIGINT REFERENCES us_candidate(id),
    position_id BIGINT REFERENCES us_position(id),
    symbol VARCHAR(20) NOT NULL,
    side VARCHAR(4) NOT NULL CHECK (side IN ('BUY', 'SELL')),
    quantity NUMERIC(18,6) NOT NULL,
    limit_price NUMERIC(18,6) NOT NULL,
    reason VARCHAR(40),
    moomoo_order_id VARCHAR(40),
    status VARCHAR(12) NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'WORKING', 'FILLED', 'CANCELLED', 'FAILED')),
    filled_qty NUMERIC(18,6) NOT NULL DEFAULT 0,
    avg_price NUMERIC(18,6),
    note TEXT,
    placed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_us_broker_order_live ON us_broker_order(symbol)
    WHERE status IN ('PENDING', 'WORKING');                       -- at most one live order per stock
