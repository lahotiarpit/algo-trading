-- Manual options paper trades (simulated only; nothing is sent to Kite).
-- Kept apart from the VCP cash paper account so its capital and risk rules are unaffected.
CREATE TABLE IF NOT EXISTS options_paper_trade (
    id              BIGSERIAL PRIMARY KEY,
    tradingsymbol   TEXT NOT NULL,
    instrument_token BIGINT NOT NULL,
    underlying      TEXT NOT NULL,
    option_type     TEXT NOT NULL CHECK (option_type IN ('CE','PE')),
    strike          NUMERIC NOT NULL,
    expiry          DATE NOT NULL,
    lot_size        INT NOT NULL,
    lots            INT NOT NULL CHECK (lots > 0),
    side            TEXT NOT NULL DEFAULT 'LONG' CHECK (side IN ('LONG','SHORT')),
    entry_limit     NUMERIC NOT NULL,
    entry_price     NUMERIC NOT NULL,
    entry_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    entry_fees      NUMERIC NOT NULL DEFAULT 0,
    underlying_at_entry NUMERIC,
    stop_price      NUMERIC,
    target_price    NUMERIC,
    exit_price      NUMERIC,
    exit_at         TIMESTAMPTZ,
    exit_fees       NUMERIC,
    exit_reason     TEXT,
    pnl             NUMERIC,
    status          TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','CLOSED')),
    note            TEXT
);
