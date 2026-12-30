-- First ensure we're connected to the right database
\c newsdb;

-- Required memory settings
ALTER SYSTEM SET work_mem = '65536kB';
ALTER SYSTEM SET maintenance_work_mem = '1048576kB';
ALTER SYSTEM SET checkpoint_timeout = '900s';
ALTER SYSTEM SET autovacuum_work_mem = '1048576kB';
ALTER SYSTEM SET autovacuum_vacuum_cost_delay = '20ms';
SELECT pg_reload_conf();

-- Create the vector extension if it doesn't exist
CREATE EXTENSION IF NOT EXISTS vector;

-- Verify the extension was created
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_extension
        WHERE extname = 'vector'
    ) THEN
        RAISE EXCEPTION 'Vector extension not installed properly';
    END IF;
END
$$;

-- Create function to convert float array to vector
CREATE OR REPLACE FUNCTION array_to_vector(arr float[])
RETURNS vector
AS $$
BEGIN
    RETURN arr::vector;
END;
$$ LANGUAGE plpgsql IMMUTABLE;

-- ============================================================
-- Topics table (must be created before tables that reference it)
-- ============================================================
CREATE TABLE IF NOT EXISTS topics (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE,
    description TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
);

-- Migration: add language column if it doesn't exist
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='topics' AND column_name='language'
    ) THEN
        ALTER TABLE topics ADD COLUMN language VARCHAR NOT NULL DEFAULT 'en';
    END IF;
END $$;

-- Insert default topic if it doesn't exist
INSERT INTO topics (name, slug, description)
VALUES ('Default', 'default', 'Default topic')
ON CONFLICT (slug) DO NOTHING;

-- ============================================================
-- News table with vector support
-- ============================================================
CREATE TABLE IF NOT EXISTS news (
    id SERIAL PRIMARY KEY,
    topic_id INTEGER NOT NULL DEFAULT 1 REFERENCES topics(id),
    title TEXT NOT NULL,
    summary TEXT,
    url TEXT NOT NULL,
    source_url TEXT NOT NULL,
    first_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
    last_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
    hit_count INTEGER NOT NULL DEFAULT 1,
    embedding vector(1024),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
);

-- Migration: add topic_id column if it doesn't exist
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='news' AND column_name='topic_id'
    ) THEN
        ALTER TABLE news ADD COLUMN topic_id INTEGER NOT NULL DEFAULT 1;
        ALTER TABLE news ADD CONSTRAINT fk_news_topic FOREIGN KEY (topic_id) REFERENCES topics(id);
    END IF;
END $$;

-- Drop old unique index on url (now unique per topic)
DROP INDEX IF EXISTS news_url_idx;

-- Create unique index on (topic_id, url)
CREATE UNIQUE INDEX IF NOT EXISTS uix_news_topic_url ON news(topic_id, url);

-- Create index on topic_id
CREATE INDEX IF NOT EXISTS idx_news_topic_id ON news(topic_id);

-- Create index on source URL for quick filtering by source
CREATE INDEX IF NOT EXISTS news_source_url_idx ON news(source_url);

-- Create index on timestamps for time-based filtering
CREATE INDEX IF NOT EXISTS news_first_seen_idx ON news(first_seen_at);
CREATE INDEX IF NOT EXISTS news_last_seen_idx ON news(last_seen_at);

-- Create vector index for similarity search
CREATE INDEX IF NOT EXISTS news_embedding_idx ON news USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);

-- ============================================================
-- News clusters table
-- ============================================================
CREATE TABLE IF NOT EXISTS news_clusters (
    id SERIAL PRIMARY KEY,
    topic_id INTEGER NOT NULL DEFAULT 1 REFERENCES topics(id),
    hours INTEGER NOT NULL,
    min_similarity FLOAT NOT NULL,
    clusters JSONB NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
);

-- Migration: add topic_id column if it doesn't exist
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='news_clusters' AND column_name='topic_id'
    ) THEN
        ALTER TABLE news_clusters ADD COLUMN topic_id INTEGER NOT NULL DEFAULT 1;
        ALTER TABLE news_clusters ADD CONSTRAINT fk_news_clusters_topic FOREIGN KEY (topic_id) REFERENCES topics(id);
    END IF;
END $$;

-- Drop old constraints/indexes that don't include topic_id
DROP INDEX IF EXISTS news_clusters_lookup_idx;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'news_clusters_hours_min_similarity_key') THEN
        ALTER TABLE news_clusters DROP CONSTRAINT news_clusters_hours_min_similarity_key;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'uix_hours_similarity') THEN
        ALTER TABLE news_clusters DROP CONSTRAINT uix_hours_similarity;
    END IF;
END $$;

-- Create new composite index and unique constraint with topic_id
CREATE INDEX IF NOT EXISTS idx_clusters_topic_hours_similarity ON news_clusters(topic_id, hours, min_similarity);
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'uix_topic_hours_similarity') THEN
        ALTER TABLE news_clusters ADD CONSTRAINT uix_topic_hours_similarity UNIQUE (topic_id, hours, min_similarity);
    END IF;
END $$;

-- ============================================================
-- News UMAP table
-- ============================================================
CREATE TABLE IF NOT EXISTS news_umap (
    id SERIAL PRIMARY KEY,
    topic_id INTEGER NOT NULL DEFAULT 1 REFERENCES topics(id),
    hours INTEGER NOT NULL,
    visualization JSONB NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
);

-- Migration: add topic_id column if it doesn't exist
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='news_umap' AND column_name='topic_id'
    ) THEN
        ALTER TABLE news_umap ADD COLUMN topic_id INTEGER NOT NULL DEFAULT 1;
        ALTER TABLE news_umap ADD CONSTRAINT fk_news_umap_topic FOREIGN KEY (topic_id) REFERENCES topics(id);
    END IF;
END $$;

-- Add min_similarity column if it doesn't exist
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_name='news_umap' AND column_name='min_similarity'
    ) THEN
        ALTER TABLE news_umap ADD COLUMN min_similarity FLOAT NOT NULL DEFAULT 0.6;
    END IF;
END $$;

-- Drop old constraints/indexes that don't include topic_id
DROP INDEX IF EXISTS news_umap_hours_idx;
DROP INDEX IF EXISTS idx_umap_hours_similarity;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'uix_umap_hours_similarity') THEN
        ALTER TABLE news_umap DROP CONSTRAINT uix_umap_hours_similarity;
    END IF;
END $$;

-- Create new composite index and unique constraint with topic_id
CREATE INDEX IF NOT EXISTS idx_umap_topic_hours_similarity ON news_umap(topic_id, hours, min_similarity);
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'uix_umap_topic_hours_similarity') THEN
        ALTER TABLE news_umap ADD CONSTRAINT uix_umap_topic_hours_similarity UNIQUE (topic_id, hours, min_similarity);
    END IF;
END $$;

-- ============================================================
-- Preference vectors table
-- ============================================================
CREATE TABLE IF NOT EXISTS preference_vectors (
    id SERIAL PRIMARY KEY,
    topic_id INTEGER NOT NULL DEFAULT 1 REFERENCES topics(id),
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    embedding vector(1024),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
);

-- Migration: add topic_id column if it doesn't exist
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='preference_vectors' AND column_name='topic_id'
    ) THEN
        ALTER TABLE preference_vectors ADD COLUMN topic_id INTEGER NOT NULL DEFAULT 1;
        ALTER TABLE preference_vectors ADD CONSTRAINT fk_preference_vectors_topic FOREIGN KEY (topic_id) REFERENCES topics(id);
    END IF;
END $$;

-- Drop old unique index on title (now unique per topic)
DROP INDEX IF EXISTS preference_vectors_title_idx;

-- Create unique index on (topic_id, title)
CREATE UNIQUE INDEX IF NOT EXISTS uix_preference_vectors_topic_title ON preference_vectors(topic_id, title);

-- Create index on topic_id
CREATE INDEX IF NOT EXISTS idx_preference_vectors_topic_id ON preference_vectors(topic_id);

-- Create vector index for similarity search
CREATE INDEX IF NOT EXISTS preference_vectors_embedding_idx ON preference_vectors USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);

-- ============================================================
-- Phase 1: News RSS metadata columns
-- ============================================================
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='news' AND column_name='published_at') THEN
        ALTER TABLE news ADD COLUMN published_at TIMESTAMP WITH TIME ZONE;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='news' AND column_name='image_url') THEN
        ALTER TABLE news ADD COLUMN image_url TEXT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='news' AND column_name='author') THEN
        ALTER TABLE news ADD COLUMN author TEXT;
    END IF;
END $$;

-- ============================================================
-- Phase 1: Sources table (replaces SQLite urls.db)
-- ============================================================
CREATE TABLE IF NOT EXISTS sources (
    id SERIAL PRIMARY KEY,
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    type VARCHAR(32) NOT NULL DEFAULT 'rss',
    name TEXT,
    language VARCHAR(16),
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    scrape_full_text BOOLEAN NOT NULL DEFAULT FALSE,
    etag TEXT,
    last_modified TEXT,
    last_crawled_at TIMESTAMP WITH TIME ZONE,
    last_error TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    CONSTRAINT uix_sources_topic_url UNIQUE (topic_id, url)
);
CREATE INDEX IF NOT EXISTS idx_sources_topic_id ON sources(topic_id);

-- ============================================================
-- Phase 2: Scheduled Editions & Synthesized Stories
-- ============================================================
CREATE TABLE IF NOT EXISTS editions (
    id SERIAL PRIMARY KEY,
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    edition_date DATE NOT NULL,
    slot VARCHAR(32) NOT NULL DEFAULT 'daily',
    window_hours INTEGER NOT NULL DEFAULT 24,
    status VARCHAR(32) NOT NULL DEFAULT 'published',
    article_count INTEGER NOT NULL DEFAULT 0,
    source_count INTEGER NOT NULL DEFAULT 0,
    story_count INTEGER NOT NULL DEFAULT 0,
    model_name VARCHAR(128),
    error_message TEXT,
    published_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    CONSTRAINT uix_editions_topic_date_slot UNIQUE (topic_id, edition_date, slot)
);
CREATE INDEX IF NOT EXISTS idx_editions_topic_date ON editions(topic_id, edition_date);

CREATE TABLE IF NOT EXISTS stories (
    id SERIAL PRIMARY KEY,
    edition_id INTEGER NOT NULL REFERENCES editions(id) ON DELETE CASCADE,
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    rank INTEGER NOT NULL,
    cluster_key VARCHAR(128),
    headline TEXT NOT NULL,
    short_summary TEXT NOT NULL,
    category_tag VARCHAR(128),
    talking_points JSONB NOT NULL DEFAULT '[]'::jsonb,
    perspectives JSONB NOT NULL DEFAULT '[]'::jsonb,
    background TEXT,
    quote JSONB,
    timeline JSONB NOT NULL DEFAULT '[]'::jsonb,
    citations JSONB NOT NULL DEFAULT '[]'::jsonb,
    image_url TEXT,
    source_count INTEGER NOT NULL DEFAULT 0,
    article_count INTEGER NOT NULL DEFAULT 0,
    score FLOAT NOT NULL DEFAULT 0.0,
    is_developing BOOLEAN NOT NULL DEFAULT FALSE,
    synthesized BOOLEAN NOT NULL DEFAULT FALSE,
    centroid_embedding vector(1024),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_stories_edition_rank ON stories(edition_id, rank);
CREATE INDEX IF NOT EXISTS idx_stories_topic_created ON stories(topic_id, created_at);

CREATE TABLE IF NOT EXISTS story_translations (
    id SERIAL PRIMARY KEY,
    story_id INTEGER NOT NULL REFERENCES stories(id) ON DELETE CASCADE,
    language VARCHAR(16) NOT NULL,
    headline TEXT NOT NULL,
    short_summary TEXT NOT NULL,
    category_tag VARCHAR(128),
    talking_points JSONB NOT NULL DEFAULT '[]'::jsonb,
    perspectives JSONB NOT NULL DEFAULT '[]'::jsonb,
    background TEXT,
    quote JSONB,
    model_name VARCHAR(128),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    CONSTRAINT uix_story_translations_story_lang UNIQUE (story_id, language)
);
CREATE INDEX IF NOT EXISTS idx_story_translations_story_id ON story_translations(story_id);


