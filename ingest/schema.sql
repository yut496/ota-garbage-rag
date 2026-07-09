-- D1: チャンク本文/メタの単一テーブル（Vectorize の id と 1:1）。
-- 既存 rag.py の Chunk dataclass（text/category/source_url/section/last_verified）に対応。
DROP TABLE IF EXISTS chunks;
CREATE TABLE chunks (
  id            TEXT PRIMARY KEY,   -- Vectorize の id と同一（内容ハッシュ）
  text          TEXT NOT NULL,      -- 見出しを先頭に残した本文
  category      TEXT NOT NULL,      -- raw では "未分類"（Phase B で URL_CATEGORY を部分適用予定）
  source_url    TEXT NOT NULL,
  section       TEXT NOT NULL,
  last_verified TEXT NOT NULL       -- YYYY-MM-DD
);
CREATE INDEX idx_chunks_category ON chunks(category);
