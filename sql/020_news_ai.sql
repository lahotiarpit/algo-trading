-- AI reading of each news item (services.news.classify): kept so an item is never classified twice.
ALTER TABLE news_item ADD COLUMN IF NOT EXISTS ai_relevant boolean;
ALTER TABLE news_item ADD COLUMN IF NOT EXISTS ai_materiality text;     -- high | medium | low
ALTER TABLE news_item ADD COLUMN IF NOT EXISTS ai_direction text;       -- positive | negative | mixed | unclear
ALTER TABLE news_item ADD COLUMN IF NOT EXISTS ai_reason text;
ALTER TABLE news_item ADD COLUMN IF NOT EXISTS ai_model text;
ALTER TABLE news_item ADD COLUMN IF NOT EXISTS ai_at timestamptz;
