-- Rule-driven option paper trades (services.options.strategy_paper). Simulated only; nothing is sent to a broker.
CREATE TABLE IF NOT EXISTS strategy_paper_trade (
    id               BIGSERIAL PRIMARY KEY,
    trade_date       DATE NOT NULL,
    strategy         TEXT NOT NULL,            -- ema_cross | mtbpm | mtbpm_st (MTBPM + SuperTrend)
    signal_symbol    TEXT NOT NULL,            -- futures the rule runs on, e.g. NIFTY26DECFUT
    option_symbol    TEXT NOT NULL,            -- e.g. NIFTY26D2225700CE
    exchange         TEXT NOT NULL,
    side             TEXT NOT NULL CHECK (side IN ('LONG','SHORT')),   -- LONG -> call, SHORT -> put
    units            NUMERIC NOT NULL,         -- rupees per 1 point of premium (lot size x multiplier)
    signal_bar       TIMESTAMP NOT NULL,       -- IST start of the 5-minute bar that fired
    entry_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    entry_price      NUMERIC NOT NULL,
    underlying_entry NUMERIC NOT NULL,
    stop             NUMERIC NOT NULL,         -- on the signal futures
    target           NUMERIC NOT NULL,
    exit_at          TIMESTAMPTZ,
    exit_price       NUMERIC,
    underlying_exit  NUMERIC,
    exit_reason      TEXT,
    fees             NUMERIC,
    pnl              NUMERIC,
    status           TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','CLOSED')),
    UNIQUE (trade_date, strategy, signal_symbol)
);
