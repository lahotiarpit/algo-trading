-- Stock news + price-shock watcher (services.news.watcher). Idempotent.
CREATE TABLE IF NOT EXISTS news_item (
    id            bigserial PRIMARY KEY,
    source        text        NOT NULL,              -- NSE | feed name
    ext_id        text        NOT NULL,              -- source's own id (NSE seq_id, RSS guid/link)
    published_at  timestamptz,
    seen_at       timestamptz NOT NULL DEFAULT now(),
    symbols       text[]      NOT NULL DEFAULT '{}', -- watched stocks it mentions
    category      text,
    headline      text        NOT NULL,
    body          text,
    url           text,
    priority      text        NOT NULL,              -- HIGH | NORMAL | IGNORE
    alerted       boolean     NOT NULL DEFAULT false,
    UNIQUE (source, ext_id)
);
CREATE INDEX IF NOT EXISTS ix_news_item_symbols ON news_item USING gin (symbols);
CREATE INDEX IF NOT EXISTS ix_news_item_seen ON news_item (seen_at);

CREATE TABLE IF NOT EXISTS market_shock (
    id      bigserial PRIMARY KEY,
    at      timestamptz NOT NULL DEFAULT now(),
    symbol  text        NOT NULL,
    kind    text        NOT NULL,                    -- DAY_MOVE | FAST_MOVE | VOLUME
    detail  jsonb       NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_market_shock_at ON market_shock (at);
