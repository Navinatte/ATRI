ALTER TABLE token_statistics
    ADD COLUMN IF NOT EXISTS cached_tokens INT;

COMMENT ON COLUMN token_statistics.cached_tokens IS '本次请求命中的提示词缓存 token 数，NULL 表示供应商未上报';
