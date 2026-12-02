ALTER TABLE crawl_status
ADD COLUMN IF NOT EXISTS rest_results JSONB;
