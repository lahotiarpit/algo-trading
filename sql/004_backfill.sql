-- Historical backfill support (README §16). Idempotent.

CREATE TABLE IF NOT EXISTS candle_5m (
    instrument_token BIGINT NOT NULL REFERENCES instrument(instrument_token),
    ts TIMESTAMPTZ NOT NULL,          -- bar start time, UTC
    open NUMERIC(18,6) NOT NULL,
    high NUMERIC(18,6) NOT NULL,
    low NUMERIC(18,6) NOT NULL,
    close NUMERIC(18,6) NOT NULL,
    volume BIGINT NOT NULL DEFAULT 0,
    oi BIGINT,
    PRIMARY KEY (instrument_token, ts)
);

-- One gap record per instrument/timeframe/start, so re-runs don't duplicate gaps.
CREATE UNIQUE INDEX IF NOT EXISTS ux_data_gap_key
ON data_gap(instrument_token, timeframe, gap_start);

ALTER TABLE data_gap ADD COLUMN IF NOT EXISTS reason VARCHAR(200);
