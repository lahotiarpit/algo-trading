-- Telegram approval buttons and inbound commands. Idempotent.

-- Optional Telegram inline keyboard sent with an alert (e.g. Approve / Reject on a new candidate).
ALTER TABLE alert_outbox ADD COLUMN IF NOT EXISTS reply_markup JSONB;
-- The Telegram getUpdates offset is kept in alert_cursor under source 'telegram_updates'.
