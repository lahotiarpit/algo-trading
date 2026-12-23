-- Whose instrument numbers this database holds (INDIA_BROKER, shared/broker/market.py). One row. Idempotent.
CREATE TABLE IF NOT EXISTS market_source (
    only_row BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (only_row),
    broker VARCHAR(40) NOT NULL,
    claimed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- Databases filled before this setting existed hold Kite's numbers.
INSERT INTO market_source (broker) SELECT 'kite' WHERE EXISTS (SELECT 1 FROM instrument) ON CONFLICT DO NOTHING;
