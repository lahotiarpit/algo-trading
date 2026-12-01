-- Initial trading schema (README §9). All timestamps are UTC (TIMESTAMPTZ).

CREATE TABLE IF NOT EXISTS instrument (
    instrument_token BIGINT PRIMARY KEY,
    exchange VARCHAR(20) NOT NULL,
    tradingsymbol VARCHAR(100) NOT NULL,
    name VARCHAR(200),
    segment VARCHAR(40),
    instrument_type VARCHAR(20),
    underlying VARCHAR(100),
    option_type VARCHAR(2) CHECK (option_type IN ('CE','PE')),
    expiry DATE,
    strike NUMERIC(18,4),
    lot_size INTEGER,
    tick_size NUMERIC(18,6),
    sector VARCHAR(100),
    active BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_instrument_exchange_symbol
ON instrument(exchange, tradingsymbol);

-- Derivative lookup key: underlying + expiry + strike + option_type (README §12)
CREATE INDEX IF NOT EXISTS ix_instrument_derivative_key
ON instrument(underlying, expiry, strike, option_type);

-- Raw ticks, partitioned by day for retention (README §9 note).
CREATE TABLE IF NOT EXISTS market_tick (
    instrument_token BIGINT NOT NULL,
    ts TIMESTAMPTZ NOT NULL,
    last_price NUMERIC(18,6),
    volume BIGINT,
    oi BIGINT,
    bid_price NUMERIC(18,6),
    ask_price NUMERIC(18,6),
    raw JSONB,
    PRIMARY KEY (instrument_token, ts)
) PARTITION BY RANGE (ts);

CREATE TABLE IF NOT EXISTS market_tick_default PARTITION OF market_tick DEFAULT;

CREATE TABLE IF NOT EXISTS candle_1m (
    instrument_token BIGINT NOT NULL REFERENCES instrument(instrument_token),
    ts TIMESTAMPTZ NOT NULL,
    open NUMERIC(18,6) NOT NULL,
    high NUMERIC(18,6) NOT NULL,
    low NUMERIC(18,6) NOT NULL,
    close NUMERIC(18,6) NOT NULL,
    volume BIGINT NOT NULL DEFAULT 0,
    oi BIGINT,
    complete BOOLEAN NOT NULL DEFAULT TRUE,
    PRIMARY KEY (instrument_token, ts)
);

CREATE TABLE IF NOT EXISTS candle_1d (
    instrument_token BIGINT NOT NULL REFERENCES instrument(instrument_token),
    ts DATE NOT NULL,
    open NUMERIC(18,6) NOT NULL,
    high NUMERIC(18,6) NOT NULL,
    low NUMERIC(18,6) NOT NULL,
    close NUMERIC(18,6) NOT NULL,
    volume BIGINT NOT NULL DEFAULT 0,
    oi BIGINT,
    PRIMARY KEY (instrument_token, ts)
);

CREATE TABLE IF NOT EXISTS data_gap (
    id BIGSERIAL PRIMARY KEY,
    instrument_token BIGINT NOT NULL,
    timeframe VARCHAR(10) NOT NULL,
    gap_start TIMESTAMPTZ NOT NULL,
    gap_end TIMESTAMPTZ NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'OPEN',  -- OPEN, BACKFILLED, INCOMPLETE
    detected_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS feature_snapshot (
    instrument_token BIGINT NOT NULL REFERENCES instrument(instrument_token),
    timeframe VARCHAR(10) NOT NULL,
    ts TIMESTAMPTZ NOT NULL,
    features JSONB NOT NULL,
    feature_version VARCHAR(50) NOT NULL,
    PRIMARY KEY (instrument_token, timeframe, ts, feature_version)
);

CREATE TABLE IF NOT EXISTS trade_candidate (
    id BIGSERIAL PRIMARY KEY,
    instrument_token BIGINT NOT NULL REFERENCES instrument(instrument_token),
    strategy VARCHAR(100) NOT NULL,
    generated_at TIMESTAMPTZ NOT NULL,
    direction VARCHAR(10) NOT NULL CHECK (direction IN ('LONG','SHORT')),
    score NUMERIC(8,4) NOT NULL,
    entry_low NUMERIC(18,6),
    entry_high NUMERIC(18,6),
    stop_price NUMERIC(18,6),
    target_price NUMERIC(18,6),
    max_attempts INTEGER NOT NULL DEFAULT 3,
    attempts_used INTEGER NOT NULL DEFAULT 0,
    expires_at TIMESTAMPTZ,
    rationale JSONB NOT NULL,
    status VARCHAR(30) NOT NULL DEFAULT 'PROPOSED',
    approved_by VARCHAR(100),
    approved_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS broker_order (
    id BIGSERIAL PRIMARY KEY,
    client_order_id UUID NOT NULL UNIQUE,
    broker_order_id VARCHAR(100),
    candidate_id BIGINT REFERENCES trade_candidate(id),
    broker_mode VARCHAR(10) NOT NULL CHECK (broker_mode IN ('paper','live')),
    instrument_token BIGINT NOT NULL REFERENCES instrument(instrument_token),
    side VARCHAR(10) NOT NULL CHECK (side IN ('BUY','SELL')),
    order_type VARCHAR(20) NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    filled_quantity INTEGER NOT NULL DEFAULT 0,
    limit_price NUMERIC(18,6),
    trigger_price NUMERIC(18,6),
    state VARCHAR(40) NOT NULL,
    attempt_no INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    broker_payload JSONB
);

CREATE TABLE IF NOT EXISTS execution_fill (
    id BIGSERIAL PRIMARY KEY,
    broker_order_id VARCHAR(100) NOT NULL,
    fill_id VARCHAR(100),
    filled_at TIMESTAMPTZ NOT NULL,
    quantity INTEGER NOT NULL,
    price NUMERIC(18,6) NOT NULL,
    fees NUMERIC(18,6) DEFAULT 0,
    raw JSONB,
    UNIQUE (broker_order_id, fill_id)
);

CREATE TABLE IF NOT EXISTS position (
    instrument_token BIGINT NOT NULL REFERENCES instrument(instrument_token),
    broker_mode VARCHAR(10) NOT NULL CHECK (broker_mode IN ('paper','live')),
    quantity INTEGER NOT NULL,
    average_price NUMERIC(18,6) NOT NULL,
    realised_pnl NUMERIC(18,6) NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (instrument_token, broker_mode)
);

CREATE TABLE IF NOT EXISTS risk_event (
    id BIGSERIAL PRIMARY KEY,
    event_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    severity VARCHAR(20) NOT NULL,
    rule_code VARCHAR(100) NOT NULL,
    message TEXT NOT NULL,
    context JSONB
);

-- Audit trail for AI agent activity (README §24): prompts, tool calls, outputs, approvals. No secrets.
CREATE TABLE IF NOT EXISTS agent_audit (
    id BIGSERIAL PRIMARY KEY,
    event_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    agent VARCHAR(100) NOT NULL,
    event_type VARCHAR(40) NOT NULL,
    payload JSONB NOT NULL
);
