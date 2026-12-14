-- Manual NSE equity paper trades (simulated only; nothing is sent to Kite). Apart from the VCP account.
-- A trade with two targets is stored as two legs (same group_id), each with its own target.
CREATE TABLE IF NOT EXISTS equity_paper_trade (
    id              BIGSERIAL PRIMARY KEY,
    group_id        BIGINT,
    tradingsymbol   TEXT NOT NULL,
    instrument_token BIGINT NOT NULL,
    qty             INT NOT NULL CHECK (qty > 0),
    entry_limit     NUMERIC NOT NULL,
    entry_price     NUMERIC,                          -- NULL while PENDING
    entry_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    stop_price      NUMERIC,
    target_price    NUMERIC,
    intraday        BOOLEAN NOT NULL DEFAULT false,   -- true: square off at 15:20 the same day
    exit_price      NUMERIC,
    exit_at         TIMESTAMPTZ,
    fees            NUMERIC,                          -- both sides, set at exit (intraday or delivery rates)
    exit_reason     TEXT,
    pnl             NUMERIC,
    status          TEXT NOT NULL DEFAULT 'OPEN',     -- PENDING (limit waiting) | OPEN | CLOSED | CANCELLED
    note            TEXT
);
-- Allow the waiting/cancelled states on tables created before they existed.
ALTER TABLE equity_paper_trade ALTER COLUMN entry_price DROP NOT NULL;
ALTER TABLE equity_paper_trade DROP CONSTRAINT IF EXISTS equity_paper_trade_status_check;
ALTER TABLE equity_paper_trade ADD CONSTRAINT equity_paper_trade_status_check
    CHECK (status IN ('PENDING','OPEN','CLOSED','CANCELLED'));
-- Short selling (intraday only, as in a cash MIS short): sell first at the bid, buy back at the offer.
ALTER TABLE equity_paper_trade ADD COLUMN IF NOT EXISTS side TEXT NOT NULL DEFAULT 'LONG';
ALTER TABLE equity_paper_trade DROP CONSTRAINT IF EXISTS equity_paper_trade_side_check;
ALTER TABLE equity_paper_trade ADD CONSTRAINT equity_paper_trade_side_check CHECK (side IN ('LONG','SHORT'));
