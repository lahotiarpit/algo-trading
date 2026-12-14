-- Latest live US price per symbol, from the read-only Moomoo feed (services.us.moomoo_feed). Idempotent.
CREATE TABLE IF NOT EXISTS us_quote (
    symbol VARCHAR(20) PRIMARY KEY,
    session DATE NOT NULL,                      -- US trading day (ET) the quote belongs to
    last NUMERIC(18,6) NOT NULL,
    open NUMERIC(18,6), high NUMERIC(18,6), low NUMERIC(18,6), prev_close NUMERIC(18,6),
    quote_time VARCHAR(32),                     -- as Moomoo reports it (exchange time)
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
