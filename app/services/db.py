"""PostgreSQL database engine, session helpers, migrations, and SQLite->PG source migration."""
import logging
import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
# Import all models so Base.metadata registers every table
from app.models import (
    Base as NewsBase,
    Edition,
    NewsClusters,
    NewsItem,
    NewsUMAP,
    PreferenceVector,
    Source,
    Story,
    Topic,
)

logger = logging.getLogger(__name__)

# PostgreSQL async engine
async_engine = create_async_engine(
    settings.DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://"),
    echo=settings.DEBUG,
)
AsyncSessionLocal = sessionmaker(
    bind=async_engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


def _parse_iso_datetime(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


async def migrate_sqlite_urls_to_postgres(session: AsyncSession, sqlite_path: Optional[str] = None) -> int:
    """One-time idempotent migration of legacy SQLite `urls` rows into PostgreSQL `sources`."""
    path = sqlite_path or settings.SQLITE_PATH
    if not path or not os.path.exists(path):
        return 0

    try:
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='urls'")
        if not cursor.fetchone():
            conn.close()
            return 0
        cursor.execute("SELECT * FROM urls")
        rows = cursor.fetchall()
        conn.close()
    except Exception as exc:
        logger.warning(f"Skipping legacy SQLite URL migration from {path}: {exc}")
        return 0

    if not rows:
        return 0

    # Resolve valid topic IDs so orphaned rows map cleanly to the default topic
    topic_res = await session.execute(select(Topic.id, Topic.slug))
    valid_topic_ids = {row.id for row in topic_res.all()}
    default_topic = await ensure_default_topic(session)
    valid_topic_ids.add(default_topic.id)

    migrated = 0
    for row in rows:
        keys = row.keys()
        topic_id = row["topic_id"] if "topic_id" in keys and row["topic_id"] in valid_topic_ids else default_topic.id
        url = (row["url"] or "").strip()
        if not url:
            continue
        source_type = row["type"] if row["type"] in ("rss", "homepage") else "rss"
        last_crawled = _parse_iso_datetime(row["last_crawled_at"] if "last_crawled_at" in keys else None)

        stmt = (
            pg_insert(Source)
            .values(
                topic_id=topic_id,
                url=url,
                type=source_type,
                enabled=True,
                scrape_full_text=(source_type == "homepage"),
                last_crawled_at=last_crawled,
            )
            .on_conflict_do_nothing(constraint="uix_sources_topic_url")
        )
        res = await session.execute(stmt)
        if res.rowcount:
            migrated += res.rowcount

    await session.commit()
    if migrated:
        logger.info(f"Migrated {migrated} legacy URLs from SQLite ({path}) into PostgreSQL sources")
    return migrated


async def init_db():
    """Initialize PostgreSQL tables and run idempotent schema migrations."""
    async with async_engine.begin() as conn:
        # Ensure pgvector extension is enabled before creating vector columns
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))

        # Create all ORM tables if they don't exist
        await conn.run_sync(NewsBase.metadata.create_all)

        # ---- Legacy multi-topic migrations ----
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS topics (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                slug TEXT NOT NULL UNIQUE,
                description TEXT,
                language VARCHAR NOT NULL DEFAULT 'en',
                created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
            )
        """))
        await conn.execute(text("""
            INSERT INTO topics (name, slug, description)
            VALUES ('Default', 'default', 'Default topic')
            ON CONFLICT (slug) DO NOTHING
        """))

        # Add language to topics if missing
        result = await conn.execute(text("""
            SELECT 1 FROM information_schema.columns
            WHERE table_name='topics' AND column_name='language'
        """))
        if not result.fetchone():
            await conn.execute(text("ALTER TABLE topics ADD COLUMN language VARCHAR NOT NULL DEFAULT 'en'"))

        # Add topic_id to news if missing
        result = await conn.execute(text("""
            SELECT 1 FROM information_schema.columns
            WHERE table_name='news' AND column_name='topic_id'
        """))
        if not result.fetchone():
            await conn.execute(text("ALTER TABLE news ADD COLUMN topic_id INTEGER NOT NULL DEFAULT 1"))
            await conn.execute(text("""
                ALTER TABLE news ADD CONSTRAINT fk_news_topic
                FOREIGN KEY (topic_id) REFERENCES topics(id)
            """))

        # Phase 1: Add RSS metadata columns to news if missing
        for col_name, col_def in (
            ("published_at", "TIMESTAMP WITH TIME ZONE"),
            ("image_url", "TEXT"),
            ("author", "TEXT"),
        ):
            result = await conn.execute(text(f"""
                SELECT 1 FROM information_schema.columns
                WHERE table_name='news' AND column_name='{col_name}'
            """))
            if not result.fetchone():
                await conn.execute(text(f"ALTER TABLE news ADD COLUMN {col_name} {col_def}"))

        # Add topic_id to news_clusters if missing
        result = await conn.execute(text("""
            SELECT 1 FROM information_schema.columns
            WHERE table_name='news_clusters' AND column_name='topic_id'
        """))
        if not result.fetchone():
            await conn.execute(text("ALTER TABLE news_clusters ADD COLUMN topic_id INTEGER NOT NULL DEFAULT 1"))
            await conn.execute(text("""
                ALTER TABLE news_clusters ADD CONSTRAINT fk_news_clusters_topic
                FOREIGN KEY (topic_id) REFERENCES topics(id)
            """))

        # Ensure unique constraint uix_topic_hours_similarity exists on news_clusters
        result = await conn.execute(text("""
            SELECT 1 FROM pg_constraint WHERE conname = 'uix_topic_hours_similarity'
        """))
        if not result.fetchone():
            for old_name in ("news_clusters_hours_min_similarity_key", "uix_hours_similarity"):
                await conn.execute(text(f"""
                    DO $$ BEGIN
                        IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{old_name}') THEN
                            ALTER TABLE news_clusters DROP CONSTRAINT {old_name};
                        END IF;
                    END $$
                """))
            await conn.execute(text("""
                ALTER TABLE news_clusters
                ADD CONSTRAINT uix_topic_hours_similarity UNIQUE (topic_id, hours, min_similarity)
            """))

        # Add topic_id and min_similarity to news_umap if missing
        result = await conn.execute(text("""
            SELECT 1 FROM information_schema.columns
            WHERE table_name='news_umap' AND column_name='topic_id'
        """))
        if not result.fetchone():
            await conn.execute(text("ALTER TABLE news_umap ADD COLUMN topic_id INTEGER NOT NULL DEFAULT 1"))
            await conn.execute(text("""
                ALTER TABLE news_umap ADD CONSTRAINT fk_news_umap_topic
                FOREIGN KEY (topic_id) REFERENCES topics(id)
            """))

        result = await conn.execute(text("""
            SELECT 1 FROM information_schema.columns
            WHERE table_name='news_umap' AND column_name='min_similarity'
        """))
        if not result.fetchone():
            await conn.execute(text("ALTER TABLE news_umap ADD COLUMN min_similarity FLOAT NOT NULL DEFAULT 0.6"))

        # Ensure unique constraint uix_umap_topic_hours_similarity exists on news_umap
        result = await conn.execute(text("""
            SELECT 1 FROM pg_constraint WHERE conname = 'uix_umap_topic_hours_similarity'
        """))
        if not result.fetchone():
            for old_name in ("news_umap_hours_key", "uix_umap_hours_similarity"):
                await conn.execute(text(f"""
                    DO $$ BEGIN
                        IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{old_name}') THEN
                            ALTER TABLE news_umap DROP CONSTRAINT {old_name};
                        END IF;
                    END $$
                """))
            await conn.execute(text("""
                ALTER TABLE news_umap
                ADD CONSTRAINT uix_umap_topic_hours_similarity UNIQUE (topic_id, hours, min_similarity)
            """))

        # Add topic_id to preference_vectors if missing
        result = await conn.execute(text("""
            SELECT 1 FROM information_schema.columns
            WHERE table_name='preference_vectors' AND column_name='topic_id'
        """))
        if not result.fetchone():
            await conn.execute(text("ALTER TABLE preference_vectors ADD COLUMN topic_id INTEGER NOT NULL DEFAULT 1"))
            await conn.execute(text("""
                ALTER TABLE preference_vectors ADD CONSTRAINT fk_preference_vectors_topic
                FOREIGN KEY (topic_id) REFERENCES topics(id)
            """))

    # Perform automatic one-time migration from legacy SQLite urls.db if present
    async with AsyncSessionLocal() as session:
        await ensure_default_topic(session)
        await migrate_sqlite_urls_to_postgres(session)

    logger.info("Database migrations complete")


async def ensure_default_topic(db: AsyncSession) -> Topic:
    """Ensure the default topic exists, creating it if needed. Returns the topic."""
    result = await db.execute(
        select(Topic).filter(Topic.slug == settings.DEFAULT_TOPIC_SLUG)
    )
    topic = result.scalars().first()
    if not topic:
        topic = Topic(
            name=settings.DEFAULT_TOPIC_NAME,
            slug=settings.DEFAULT_TOPIC_SLUG,
            description="Default topic",
        )
        db.add(topic)
        await db.commit()
        await db.refresh(topic)
        logger.info(f"Created default topic: {topic.name} ({topic.slug})")
    return topic


async def get_all_topics(db: AsyncSession):
    """Get all topics ordered by name."""
    result = await db.execute(select(Topic).order_by(Topic.name))
    return result.scalars().all()


@asynccontextmanager
async def get_db_context():
    """Context manager for database sessions."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


async def get_db():
    """FastAPI dependency for database sessions."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
