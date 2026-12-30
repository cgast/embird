"""RSS-first async news crawler backed by PostgreSQL sources with conditional GET and batched embeddings."""
import asyncio
import calendar
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import feedparser
import httpx
from bs4 import BeautifulSoup
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.news import NewsItem
from app.models.source import Source
from app.models.topic import Topic
from app.services.db import AsyncSessionLocal, init_db
from app.services.embedding import EmbeddingService
from app.services.extractor import ContentExtractor

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def clean_html_snippet(raw_html: str, max_length: int = 2000) -> str:
    """Strip HTML tags from RSS summary/content and collapse whitespace."""
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "lxml")
    text = " ".join(soup.get_text(separator=" ").split())
    if len(text) > max_length:
        return text[:max_length].rstrip() + "..."
    return text


def parse_rss_entry_metadata(entry: Any) -> Dict[str, Any]:
    """Extract normalized title, url, summary, published_at, image_url, and author from a feedparser entry."""
    title = " ".join((entry.get("title") or "").split())
    link = (entry.get("link") or "").strip()

    # Prefer richest text available in the feed itself (RSS-first, no scraping)
    raw_summary = ""
    if entry.get("content") and isinstance(entry.get("content"), list):
        raw_summary = entry["content"][0].get("value", "") or ""
    if not raw_summary:
        raw_summary = entry.get("summary") or entry.get("description") or ""
    summary = clean_html_snippet(raw_summary)

    # Published timestamp
    published_at: Optional[datetime] = None
    time_struct = entry.get("published_parsed") or entry.get("updated_parsed")
    if time_struct:
        try:
            ts = calendar.timegm(time_struct)
            published_at = datetime.fromtimestamp(ts, tz=timezone.utc)
        except Exception:
            published_at = None

    # Lead image URL (media:content, media:thumbnail, or image enclosure)
    image_url: Optional[str] = None
    for media in entry.get("media_content") or []:
        url = media.get("url")
        mtype = (media.get("type") or "").lower()
        if url and (not mtype or mtype.startswith("image/")):
            image_url = url
            break
    if not image_url:
        for thumb in entry.get("media_thumbnail") or []:
            if thumb.get("url"):
                image_url = thumb["url"]
                break
    if not image_url:
        for enc in entry.get("enclosures") or []:
            href = enc.get("href") or enc.get("url")
            etype = (enc.get("type") or "").lower()
            if href and etype.startswith("image/"):
                image_url = href
                break

    author = (entry.get("author") or "").strip() or None

    return {
        "title": title,
        "url": link,
        "summary": summary or None,
        "published_at": published_at,
        "image_url": image_url,
        "author": author,
    }


class Crawler:
    """News crawler service operating RSS-first against PostgreSQL sources."""

    def __init__(self, embedding_service: Optional[EmbeddingService] = None):
        self.extractor = ContentExtractor()
        self.embedding_service = embedding_service or EmbeddingService()
        self.http_client = httpx.AsyncClient(
            timeout=settings.REQUEST_TIMEOUT,
            headers={"User-Agent": settings.USER_AGENT},
            follow_redirects=True,
        )
        self.semaphore = asyncio.Semaphore(settings.MAX_CONCURRENT_REQUESTS)

    async def _cleanup_old_news(self, session: AsyncSession):
        """Clean up old news items by retention age and per-topic max-item caps."""
        try:
            retention_date = datetime.now(timezone.utc) - timedelta(days=settings.NEWS_RETENTION_DAYS)
            await session.execute(delete(NewsItem).where(NewsItem.last_seen_at < retention_date))

            # Enforce per-topic cap so busy topics cannot evict quieter topics
            topic_result = await session.execute(select(Topic.id))
            topic_ids = [row[0] for row in topic_result.all()]
            max_per_topic = settings.NEWS_MAX_ITEMS_PER_TOPIC

            for tid in topic_ids:
                count_res = await session.execute(
                    select(func.count(NewsItem.id)).where(NewsItem.topic_id == tid)
                )
                topic_count = count_res.scalar() or 0
                if topic_count > max_per_topic:
                    subquery = (
                        select(NewsItem.id)
                        .where(NewsItem.topic_id == tid)
                        .order_by(NewsItem.last_seen_at.desc())
                        .offset(max_per_topic)
                    )
                    await session.execute(delete(NewsItem).where(NewsItem.id.in_(subquery)))

            await session.commit()
            logger.info("Completed per-topic news items cleanup")
        except Exception as exc:
            logger.error(f"Error during news cleanup: {exc}")
            await session.rollback()

    async def run_cleanup(self):
        """Run cleanup of old news items once per crawl cycle."""
        try:
            async with AsyncSessionLocal() as session:
                await self._cleanup_old_news(session)
        except Exception as exc:
            logger.error(f"Error during scheduled cleanup: {exc}")

    async def crawl_source(self, source: Source, session: Optional[AsyncSession] = None):
        """Crawl a single PostgreSQL Source and record crawl status/ETag."""
        own_session = session is None
        db = session or AsyncSessionLocal()
        try:
            # Reload attached source in this session if needed
            db_source = await db.get(Source, source.id) if own_session else source
            if not db_source or not db_source.enabled:
                return

            if db_source.type == "rss":
                await self._crawl_rss(db_source, db)
            else:
                await self._crawl_homepage(db_source, db)

            db_source.last_crawled_at = datetime.now(timezone.utc)
            db_source.last_error = None
            await db.commit()
        except Exception as exc:
            logger.error(f"Error crawling {source.url}: {exc}")
            try:
                db_source = await db.get(Source, source.id) if own_session else source
                if db_source:
                    db_source.last_error = str(exc)[:500]
                    await db.commit()
            except Exception:
                await db.rollback()
        finally:
            if own_session:
                await db.close()

    async def _crawl_rss(self, source: Source, session: AsyncSession):
        """Crawl an RSS/Atom feed using conditional GET and RSS-first extraction."""
        headers: Dict[str, str] = {}
        if source.etag:
            headers["If-None-Match"] = source.etag
        if source.last_modified:
            headers["If-Modified-Since"] = source.last_modified

        async with self.semaphore:
            response = await self.http_client.get(source.url, headers=headers)

        if response.status_code == 304:
            logger.info(f"Feed unchanged (304 Not Modified): {source.url}")
            return

        response.raise_for_status()

        # Persist conditional-GET validators for future cycles
        if response.headers.get("etag"):
            source.etag = response.headers["etag"]
        if response.headers.get("last-modified"):
            source.last_modified = response.headers["last-modified"]

        feed = feedparser.parse(response.text)
        candidates: List[Dict[str, Any]] = []
        seen_links = set()

        for entry in feed.entries:
            meta = parse_rss_entry_metadata(entry)
            if not meta["title"] or not meta["url"] or meta["url"] in seen_links:
                continue
            seen_links.add(meta["url"])
            candidates.append(meta)

        if not candidates:
            return

        scrape_full = bool(source.scrape_full_text or settings.CRAWLER_RSS_SCRAPE_FULL_TEXT)
        await self._ingest_candidates(
            session=session,
            candidates=candidates,
            source_url=source.url,
            topic_id=source.topic_id,
            scrape_full_text=scrape_full,
        )

    async def _crawl_homepage(self, source: Source, session: AsyncSession):
        """Crawl an HTML homepage and extract article links."""
        async with self.semaphore:
            response = await self.http_client.get(source.url)
            response.raise_for_status()

        links = self.extractor.extract_links(response.text, source.url)
        candidates = [
            {
                "title": link_info["title"],
                "url": link_info["url"],
                "summary": None,
                "published_at": None,
                "image_url": None,
                "author": None,
            }
            for link_info in links
            if link_info.get("title") and link_info.get("url")
        ]
        if not candidates:
            return

        await self._ingest_candidates(
            session=session,
            candidates=candidates,
            source_url=source.url,
            topic_id=source.topic_id,
            scrape_full_text=True,
        )

    async def _fetch_content(self, url: str) -> Optional[Dict[str, str]]:
        """Fetch and extract article text from a URL (used for homepages or opted-in RSS feeds)."""
        try:
            async with self.semaphore:
                response = await self.http_client.get(url)
                response.raise_for_status()
            return self.extractor.extract_content(response.text, url)
        except Exception as exc:
            logger.warning(f"Error fetching full content from {url}: {exc}")
            return None

    async def _ingest_candidates(
        self,
        session: AsyncSession,
        candidates: List[Dict[str, Any]],
        source_url: str,
        topic_id: int,
        scrape_full_text: bool,
    ):
        """Update existing articles and batch-embed/insert new articles for a feed."""
        urls = [c["url"] for c in candidates]
        existing_res = await session.execute(
            select(NewsItem).where(
                NewsItem.topic_id == topic_id,
                NewsItem.url.in_(urls),
            )
        )
        existing_map = {item.url: item for item in existing_res.scalars().all()}

        now = datetime.now(timezone.utc)
        new_candidates: List[Dict[str, Any]] = []

        for item in candidates:
            existing = existing_map.get(item["url"])
            if existing:
                existing.hit_count += 1
                existing.last_seen_at = now
                if not existing.published_at and item.get("published_at"):
                    existing.published_at = item["published_at"]
                if not existing.image_url and item.get("image_url"):
                    existing.image_url = item["image_url"]
                if not existing.author and item.get("author"):
                    existing.author = item["author"]
            else:
                new_candidates.append(item)

        if not new_candidates:
            await session.commit()
            return

        # Optionally scrape full text when explicitly requested (or homepage source)
        if scrape_full_text:
            scraped_results = await asyncio.gather(
                *(self._fetch_content(c["url"]) for c in new_candidates),
                return_exceptions=True,
            )
            enriched: List[Dict[str, Any]] = []
            for cand, scraped in zip(new_candidates, scraped_results):
                if isinstance(scraped, dict) and scraped.get("summary"):
                    cand["summary"] = scraped["summary"]
                    enriched.append(cand)
                elif cand.get("summary") or cand.get("title"):
                    # Keep RSS metadata even if scraping failed (e.g., paywall/403)
                    enriched.append(cand)
            new_candidates = enriched

        if not new_candidates:
            await session.commit()
            return

        # Batch-generate embeddings for all new items in one provider call sequence
        embed_inputs = [
            cand["title"]
            if (settings.EMBED_TITLE_ONLY or not cand.get("summary"))
            else f"{cand['title']}. {cand['summary']}"
            for cand in new_candidates
        ]
        embeddings = await self.embedding_service.get_embeddings(embed_inputs, input_type="search_document")

        added = 0
        for cand, embedding in zip(new_candidates, embeddings):
            if not embedding:
                logger.warning(f"Skipping {cand['url']}: embedding generation returned None")
                continue

            news_item = NewsItem(
                title=cand["title"],
                summary=cand.get("summary"),
                url=cand["url"],
                source_url=source_url,
                topic_id=topic_id,
                published_at=cand.get("published_at"),
                image_url=cand.get("image_url"),
                author=cand.get("author"),
                first_seen_at=now,
                last_seen_at=now,
                hit_count=1,
                embedding=embedding,
            )
            session.add(news_item)
            added += 1

        await session.commit()
        if added:
            logger.info(f"Added {added} new news items from {source_url} (topic_id={topic_id})")

    async def close(self):
        """Close the HTTP client."""
        await self.http_client.aclose()


crawler: Optional[Crawler] = None


async def start_crawler():
    """Start the crawler service loop."""
    global crawler
    try:
        await init_db()
        crawler = Crawler()
        logger.info("Crawler service initialized (RSS-first, PostgreSQL sources)")

        while True:
            await crawler.run_cleanup()

            async with AsyncSessionLocal() as session:
                result = await session.execute(
                    select(Source).where(Source.enabled.is_(True)).order_by(Source.id.asc())
                )
                sources = result.scalars().all()

            for source in sources:
                await crawler.crawl_source(source)

            logger.info(f"Crawler cycle completed ({len(sources)} sources), sleeping for {settings.CRAWLER_INTERVAL}s")
            await asyncio.sleep(settings.CRAWLER_INTERVAL)

    except Exception as exc:
        logger.error(f"Crawler service error: {exc}")
        if crawler:
            await crawler.close()


async def stop_crawler():
    """Stop the crawler service."""
    global crawler
    if crawler:
        await crawler.close()
        logger.info("Crawler service stopped")
