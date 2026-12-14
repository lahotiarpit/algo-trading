-- Manual MCX futures paper trades (simulated only; nothing is sent to Kite). Long or short, sized in lots.
-- A trade with two targets is stored as two legs (same group_id) that share the stop.
CREATE TABLE IF NOT EXISTS mcx_paper_trade (
    id              BIGSERIAL PRIMARY KEY,
    group_id        BIGINT,
    name            TEXT NOT NULL,                    -- underlying, e.g. CRUDEOIL
    tradingsymbol   TEXT NOT NULL,                    -- contract, e.g. CRUDEOIL26DECFUT
    instrument_token BIGINT NOT NULL,
    expiry          DATE NOT NULL,
    side            TEXT NOT NULL CHECK (side IN ('LONG','SHORT')),
    lots            INT NOT NULL CHECK (lots > 0),
    multiplier      NUMERIC NOT NULL,                 -- rupees per lot per 1-point move
    entry_limit     NUMERIC,                          -- NULL for a market entry
    entry_price     NUMERIC,                          -- NULL while PENDING
    entry_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    stop_price      NUMERIC,
    target_price    NUMERIC,
    intraday        BOOLEAN NOT NULL DEFAULT false,
    exit_price      NUMERIC,
    exit_at         TIMESTAMPTZ,
    fees            NUMERIC,
    exit_reason     TEXT,
    pnl             NUMERIC,
    status          TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','OPEN','CLOSED','CANCELLED')),
    note            TEXT
);
