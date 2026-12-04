-- US equities (Tiingo end-of-day data), kept apart from the Kite/NSE tables. Idempotent.

CREATE TABLE IF NOT EXISTS us_symbol (
    symbol VARCHAR(20) PRIMARY KEY,
    name TEXT,
    sector VARCHAR(80),
    universes TEXT[] NOT NULL DEFAULT '{}',
    first_date DATE,
    last_date DATE,
    status VARCHAR(20) NOT NULL DEFAULT 'ACTIVE',   -- ACTIVE | NOT_FOUND
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Split- and dividend-adjusted daily bars (Tiingo adj* fields); raw close kept for reference.
CREATE TABLE IF NOT EXISTS us_candle_1d (
    symbol VARCHAR(20) NOT NULL REFERENCES us_symbol(symbol),
    ts DATE NOT NULL,                 -- US/Eastern session date
    open NUMERIC(18,6) NOT NULL,
    high NUMERIC(18,6) NOT NULL,
    low NUMERIC(18,6) NOT NULL,
    close NUMERIC(18,6) NOT NULL,
    volume BIGINT NOT NULL DEFAULT 0,
    raw_close NUMERIC(18,6),
    PRIMARY KEY (symbol, ts)
);

-- Every Tiingo request, so separate runs share the free tier's hourly/daily limits.
CREATE TABLE IF NOT EXISTS us_api_call (
    id BIGSERIAL PRIMARY KEY,
    provider VARCHAR(20) NOT NULL,
    at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    symbol VARCHAR(20),
    status INTEGER
);
CREATE INDEX IF NOT EXISTS ix_us_api_call_at ON us_api_call(provider, at);

CREATE TABLE IF NOT EXISTS us_scan_result (
    scan_date DATE NOT NULL,
    strategy VARCHAR(60) NOT NULL,
    symbol VARCHAR(20) NOT NULL REFERENCES us_symbol(symbol),
    eligible BOOLEAN NOT NULL,
    score NUMERIC(8,2) NOT NULL,
    components JSONB NOT NULL,
    failed_rules JSONB NOT NULL,
    config_hash VARCHAR(32),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (scan_date, strategy, symbol)
);
