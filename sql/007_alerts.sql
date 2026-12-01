-- Alert outbox (README §30). Producers enqueue; a dispatcher delivers with retries.
-- Trading never waits on, or fails because of, a notification channel.

CREATE TABLE IF NOT EXISTS alert_outbox (
    id BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    channel VARCHAR(20) NOT NULL DEFAULT 'telegram',
    kind VARCHAR(40) NOT NULL,
    dedupe_key VARCHAR(120) NOT NULL UNIQUE,   -- e.g. order_event:123 -> each event alerts once
    body TEXT NOT NULL,
    sent_at TIMESTAMPTZ,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS ix_alert_outbox_pending ON alert_outbox(created_at) WHERE sent_at IS NULL;

-- How far each event source has been turned into alerts.
CREATE TABLE IF NOT EXISTS alert_cursor (
    source VARCHAR(40) PRIMARY KEY,
    last_id BIGINT NOT NULL
);
