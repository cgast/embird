"""Declarative YAML/JSON feed pack loader and PostgreSQL sync service."""
import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.source import Source
from app.models.topic import Topic
from app.services.stop_words import DEFAULT_LANGUAGE, SUPPORTED_LANGUAGES

logger = logging.getLogger(__name__)


def parse_feed_pack_file(path: Path) -> List[Dict[str, Any]]:
    """Parse a single YAML or JSON feed pack file into normalized topic definitions."""
    raw_text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        data = json.loads(raw_text)
    else:
        data = yaml.safe_load(raw_text)

    if not data:
        return []

    if isinstance(data, dict) and "topics" in data and isinstance(data["topics"], list):
        raw_topics = data["topics"]
    elif isinstance(data, list):
        raw_topics = data
    elif isinstance(data, dict) and "slug" in data:
        raw_topics = [data]
    else:
        raise ValueError(f"Unsupported feed pack structure in {path}")

    normalized: List[Dict[str, Any]] = []
    for entry in raw_topics:
        if not isinstance(entry, dict):
            continue
        slug = (entry.get("slug") or "").strip().lower()
        name = (entry.get("name") or slug).strip()
        if not slug or not name:
            continue
        language = (entry.get("language") or DEFAULT_LANGUAGE).strip().lower()
        if language not in SUPPORTED_LANGUAGES:
            language = DEFAULT_LANGUAGE

        feeds: List[Dict[str, Any]] = []
        for feed in entry.get("feeds") or entry.get("sources") or []:
            if isinstance(feed, str):
                url = feed.strip()
                if url.startswith(("http://", "https://")):
                    feeds.append({"url": url, "type": "rss", "name": None, "enabled": True, "scrape_full_text": False})
            elif isinstance(feed, dict):
                url = (feed.get("url") or "").strip()
                if not url.startswith(("http://", "https://")):
                    continue
                feeds.append(
                    {
                        "url": url,
                        "type": feed.get("type", "rss") if feed.get("type") in ("rss", "homepage") else "rss",
                        "name": (feed.get("name") or "").strip() or None,
                        "language": (feed.get("language") or "").strip().lower() or None,
                        "enabled": bool(feed.get("enabled", True)),
                        "scrape_full_text": bool(feed.get("scrape_full_text", False)),
                    }
                )

        normalized.append(
            {
                "slug": slug,
                "name": name,
                "description": (entry.get("description") or "").strip() or None,
                "language": language,
                "feeds": feeds,
            }
        )

    return normalized


def load_feed_packs(feeds_dir: Optional[str] = None) -> List[Dict[str, Any]]:
    """Load and merge all YAML/JSON feed pack files from a directory."""
    directory = Path(feeds_dir or settings.FEEDS_DIR)
    if not directory.exists() or not directory.is_dir():
        return []

    merged: Dict[str, Dict[str, Any]] = {}
    for file_path in sorted(directory.iterdir()):
        if not file_path.is_file():
            continue
        if file_path.suffix.lower() not in (".yaml", ".yml", ".json"):
            continue
        for topic_def in parse_feed_pack_file(file_path):
            slug = topic_def["slug"]
            if slug not in merged:
                merged[slug] = topic_def
            else:
                # Merge feeds by URL if multiple files contribute to the same topic
                existing_urls = {f["url"] for f in merged[slug]["feeds"]}
                for feed in topic_def["feeds"]:
                    if feed["url"] not in existing_urls:
                        merged[slug]["feeds"].append(feed)
                        existing_urls.add(feed["url"])
    return list(merged.values())


async def sync_feeds_from_directory(
    db: AsyncSession,
    feeds_dir: Optional[str] = None,
    prune: bool = False,
) -> Dict[str, int]:
    """Idempotently sync topics and RSS sources from declarative feed pack files into PostgreSQL."""
    packs = load_feed_packs(feeds_dir)
    stats = {
        "topics_created": 0,
        "topics_updated": 0,
        "sources_created": 0,
        "sources_updated": 0,
        "sources_disabled": 0,
    }

    for pack in packs:
        res = await db.execute(select(Topic).where(Topic.slug == pack["slug"]))
        topic = res.scalars().first()
        if not topic:
            topic = Topic(
                name=pack["name"],
                slug=pack["slug"],
                description=pack["description"],
                language=pack["language"],
            )
            db.add(topic)
            await db.flush()
            stats["topics_created"] += 1
        else:
            changed = False
            if topic.name != pack["name"]:
                topic.name = pack["name"]
                changed = True
            if pack["description"] is not None and topic.description != pack["description"]:
                topic.description = pack["description"]
                changed = True
            if topic.language != pack["language"]:
                topic.language = pack["language"]
                changed = True
            if changed:
                stats["topics_updated"] += 1

        existing_sources_res = await db.execute(
            select(Source).where(Source.topic_id == topic.id)
        )
        existing_by_url = {s.url: s for s in existing_sources_res.scalars().all()}
        declared_urls = set()

        for feed in pack["feeds"]:
            declared_urls.add(feed["url"])
            src = existing_by_url.get(feed["url"])
            if not src:
                src = Source(
                    topic_id=topic.id,
                    url=feed["url"],
                    type=feed["type"],
                    name=feed.get("name"),
                    language=feed.get("language"),
                    enabled=feed.get("enabled", True),
                    scrape_full_text=feed.get("scrape_full_text", False),
                )
                db.add(src)
                stats["sources_created"] += 1
            else:
                changed = False
                for field in ("type", "name", "language", "enabled", "scrape_full_text"):
                    new_val = feed.get(field)
                    if field in ("name", "language") and new_val is None:
                        continue
                    if getattr(src, field) != new_val:
                        setattr(src, field, new_val)
                        changed = True
                if changed:
                    stats["sources_updated"] += 1

        if prune:
            for url, src in existing_by_url.items():
                if url not in declared_urls and src.enabled:
                    src.enabled = False
                    stats["sources_disabled"] += 1

    await db.commit()
    logger.info(f"Feed pack sync completed: {stats}")
    return stats


async def _cli_main():
    from app.services.db import AsyncSessionLocal, init_db

    await init_db()
    async with AsyncSessionLocal() as session:
        stats = await sync_feeds_from_directory(session)
        print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    asyncio.run(_cli_main())
