-- Instrument sync support (README §12). Idempotent: safe on fresh and existing databases.

-- A symbol can be re-issued under a new token after the old one is retired, so the
-- symbol only has to be unique among ACTIVE instruments.
DROP INDEX IF EXISTS ux_instrument_exchange_symbol;
CREATE UNIQUE INDEX IF NOT EXISTS ux_instrument_active_exchange_symbol
ON instrument(exchange, tradingsymbol) WHERE active;

ALTER TABLE instrument ADD COLUMN IF NOT EXISTS exchange_token BIGINT;
ALTER TABLE instrument ADD COLUMN IF NOT EXISTS first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

-- Point-in-time universe membership, so backtests avoid survivorship bias (README §22).
CREATE TABLE IF NOT EXISTS universe_member (
    universe VARCHAR(50) NOT NULL,
    instrument_token BIGINT NOT NULL REFERENCES instrument(instrument_token),
    valid_from DATE NOT NULL,
    valid_to DATE,                    -- NULL = still a member
    PRIMARY KEY (universe, instrument_token, valid_from)
);
CREATE INDEX IF NOT EXISTS ix_universe_member_current
ON universe_member(universe) WHERE valid_to IS NULL;

CREATE TABLE IF NOT EXISTS sync_run (
    id BIGSERIAL PRIMARY KEY,
    job VARCHAR(50) NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    status VARCHAR(20) NOT NULL DEFAULT 'RUNNING',
    stats JSONB
);
