-- US paper account (end-of-day simulation), separate from the India tables. Idempotent.
CREATE TABLE IF NOT EXISTS us_candidate (
    id BIGSERIAL PRIMARY KEY,
    scan_date DATE NOT NULL,
    symbol VARCHAR(20) NOT NULL REFERENCES us_symbol(symbol),
    score NUMERIC(8,2) NOT NULL,
    trigger_price NUMERIC(18,6) NOT NULL,
    max_price NUMERIC(18,6) NOT NULL,
    stop_price NUMERIC(18,6) NOT NULL,
    quantity NUMERIC(18,6) NOT NULL,
    status VARCHAR(12) NOT NULL DEFAULT 'AWAITING'
        CHECK (status IN ('AWAITING','APPROVED','REJECTED','CANCELLED','EXPIRED','FILLED')),
    decided_by VARCHAR(80), decided_at TIMESTAMPTZ, reason TEXT,
    ref_date DATE NOT NULL, ref_close NUMERIC(18,6) NOT NULL,   -- to detect a later stock split
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (symbol, scan_date)
);
CREATE TABLE IF NOT EXISTS us_position (
    id BIGSERIAL PRIMARY KEY,
    candidate_id BIGINT NOT NULL UNIQUE REFERENCES us_candidate(id),
    symbol VARCHAR(20) NOT NULL REFERENCES us_symbol(symbol),
    quantity NUMERIC(18,6) NOT NULL,
    entry_date DATE NOT NULL, entry_price NUMERIC(18,6) NOT NULL,
    stop_price NUMERIC(18,6) NOT NULL,
    bars_held INTEGER NOT NULL DEFAULT 1,
    exit_next VARCHAR(40),                                      -- sell at the next session's open
    ref_date DATE NOT NULL, ref_close NUMERIC(18,6) NOT NULL,
    exit_date DATE, exit_price NUMERIC(18,6), exit_reason VARCHAR(40), pnl NUMERIC(18,6)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_us_position_open ON us_position(symbol) WHERE exit_date IS NULL;
CREATE TABLE IF NOT EXISTS us_paper_day (
    session DATE PRIMARY KEY,
    cash NUMERIC(18,6) NOT NULL, equity NUMERIC(18,6) NOT NULL,
    processed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
