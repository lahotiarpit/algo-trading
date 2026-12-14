-- Latest MCX futures quote per tracked commodity, written by services.commodities.watcher.
-- One row per commodity (overwritten each poll). Alerts and news reuse market_shock / news_item.
CREATE TABLE IF NOT EXISTS commodity_quote (
    name            text PRIMARY KEY,          -- MCX underlying, e.g. CRUDEOIL
    tradingsymbol   text NOT NULL,             -- contract tracked, e.g. CRUDEOIL26DECFUT
    expiry          date NOT NULL,
    ltp             numeric,
    prev_close      numeric,
    open            numeric,
    high            numeric,
    low             numeric,
    volume          bigint,
    oi              bigint,
    at              timestamptz NOT NULL DEFAULT now()
);
