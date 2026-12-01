-- Data-quality flags, and scanner results (README §17, §18). Idempotent.

CREATE TABLE IF NOT EXISTS data_quality_flag (
    id BIGSERIAL PRIMARY KEY,
    instrument_token BIGINT NOT NULL REFERENCES instrument(instrument_token),
    timeframe VARCHAR(10) NOT NULL,
    bar_date DATE NOT NULL,
    rule_code VARCHAR(60) NOT NULL,
    severity VARCHAR(10) NOT NULL CHECK (severity IN ('ERROR', 'WARN')),
    detail JSONB NOT NULL,
    detected_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (instrument_token, timeframe, bar_date, rule_code)
);

CREATE TABLE IF NOT EXISTS scan_result (
    scan_date DATE NOT NULL,                 -- last completed session the scan used
    strategy VARCHAR(100) NOT NULL,
    instrument_token BIGINT NOT NULL REFERENCES instrument(instrument_token),
    eligible BOOLEAN NOT NULL,
    score NUMERIC(6,2) NOT NULL,
    components JSONB NOT NULL,               -- component scores and the measurements behind them
    failed_rules JSONB NOT NULL,             -- eligibility rules that failed, empty when eligible
    feature_version VARCHAR(50) NOT NULL,
    config_hash VARCHAR(16) NOT NULL,        -- which scanner settings produced this row
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (scan_date, strategy, instrument_token)
);
CREATE INDEX IF NOT EXISTS ix_scan_result_rank ON scan_result(scan_date, strategy, eligible, score DESC);
