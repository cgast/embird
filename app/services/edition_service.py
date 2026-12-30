"""Scheduled Edition generator, developing-story timeline linker, and RSS/JSON publisher."""
import asyncio
import hashlib
import logging
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse
from xml.sax.saxutils import escape as xml_escape

import numpy as np
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.edition import Edition, Story, StoryTranslation
from app.models.news import NewsItem
from app.models.preference_vector import PreferenceVector
from app.models.source import Source
from app.models.topic import Topic
from app.services.faiss_service import (
    cluster_normalized_vectors,
    compute_centroid,
    normalize_vectors,
)
from app.services.synthesizer import StorySynthesizer

logger = logging.getLogger(__name__)


def extract_domain(url: str) -> str:
    """Return normalized hostname without leading www."""
    try:
        host = (urlparse(url).hostname or "").lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return url or ""


def resolve_publisher(article: NewsItem, source_name_map: Dict[str, str]) -> Tuple[str, str]:
    """Return (publisher_display_name, domain) for a NewsItem."""
    domain = extract_domain(article.url) or extract_domain(article.source_url)
    publisher = source_name_map.get(article.source_url) or domain or "Unknown"
    return publisher, domain


def score_story_cluster(articles: List[NewsItem], unique_domains: int, now: datetime) -> float:
    """Score a story cluster by source diversity, coverage volume, and recency."""
    if not articles:
        return 0.0

    total_hits = 0
    newest = None
    oldest = None
    for art in articles:
        total_hits += art.hit_count or 1
        ts = art.published_at or art.last_seen_at or art.first_seen_at or now
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if newest is None or ts > newest:
            newest = ts
        if oldest is None or ts < oldest:
            oldest = ts

    age_hours = max((now - newest).total_seconds() / 3600.0, 0.0) if newest else 0.0
    span_hours = max((newest - oldest).total_seconds() / 3600.0, 0.1) if newest and oldest else 0.1

    # Prioritize multi-publisher corroboration (Kagi News principle), then volume and recency
    decay = 0.5 ** (age_hours / 18.0)
    raw = (unique_domains * 25.0) + (len(articles) * 8.0) + (total_hits * 1.5) + (min(span_hours, 24.0) * 1.0)
    return round(raw * decay, 3)


def make_cluster_key(topic_id: int, edition_date: date, slot: str, article_ids: List[int]) -> str:
    """Create a deterministic identifier for a story cluster."""
    digest = hashlib.sha1(
        f"{topic_id}:{edition_date.isoformat()}:{slot}:{','.join(str(i) for i in sorted(article_ids))}".encode("utf-8")
    ).hexdigest()[:12]
    return f"story-{digest}"


def get_due_slot(now_utc: Optional[datetime] = None) -> Tuple[date, str]:
    """Return the most recently elapsed scheduled (edition_date, slot) in UTC."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    schedule_hours = settings.get_edition_schedule_hours()

    elapsed_today = [h for h in schedule_hours if h <= now.hour]
    if elapsed_today:
        hour = elapsed_today[-1]
        return now.date(), f"{hour:02d}:00"

    # Before today's first slot: latest slot from yesterday
    prev_day = now.date() - timedelta(days=1)
    hour = schedule_hours[-1]
    return prev_day, f"{hour:02d}:00"


async def _find_prior_timeline(
    db: AsyncSession,
    topic_id: int,
    edition_date: date,
    centroid: np.ndarray,
) -> List[Dict[str, Any]]:
    """Find matching stories from earlier editions within lookback window to build a developing timeline."""
    lookback_start = edition_date - timedelta(days=settings.EDITION_TIMELINE_LOOKBACK_DAYS)
    stmt = (
        select(Story, Edition.edition_date)
        .join(Edition, Story.edition_id == Edition.id)
        .where(
            Story.topic_id == topic_id,
            Edition.status == "published",
            Edition.edition_date >= lookback_start,
            Edition.edition_date < edition_date,
            Story.centroid_embedding.is_not(None),
        )
        .order_by(Edition.edition_date.asc(), Story.rank.asc())
    )
    res = await db.execute(stmt)
    rows = res.all()
    if not rows:
        return []

    centroid_unit = centroid / (np.linalg.norm(centroid) or 1.0)
    matches_by_date: Dict[str, Tuple[float, Dict[str, Any]]] = {}

    for prior_story, prior_date in rows:
        try:
            prior_vec = np.array(prior_story.centroid_embedding, dtype=np.float32)
            norm = float(np.linalg.norm(prior_vec))
            if norm == 0 or prior_vec.shape != centroid_unit.shape:
                continue
            sim = float(np.dot(centroid_unit, prior_vec / norm))
            if sim >= settings.EDITION_TIMELINE_SIMILARITY:
                date_key = prior_date.isoformat()
                prev_best = matches_by_date.get(date_key)
                if prev_best is None or sim > prev_best[0]:
                    matches_by_date[date_key] = (
                        sim,
                        {
                            "date": date_key,
                            "headline": prior_story.headline,
                            "summary": prior_story.short_summary,
                            "edition_id": prior_story.edition_id,
                            "story_id": prior_story.id,
                        },
                    )
        except Exception:
            continue

    return [entry for _, (_, entry) in sorted(matches_by_date.items(), key=lambda kv: kv[0])]


async def generate_edition(
    db: AsyncSession,
    topic: Topic,
    edition_date: Optional[date] = None,
    slot: str = "daily",
    window_hours: Optional[int] = None,
    force: bool = False,
    synthesizer: Optional[StorySynthesizer] = None,
) -> Edition:
    """Build and publish an immutable Edition of synthesized multi-source stories for a topic."""
    now = datetime.now(timezone.utc)
    target_date = edition_date or now.date()
    win_hours = window_hours or settings.EDITION_WINDOW_HOURS
    synth = synthesizer or StorySynthesizer()

    # Check for existing edition for (topic, date, slot)
    existing_res = await db.execute(
        select(Edition).where(
            Edition.topic_id == topic.id,
            Edition.edition_date == target_date,
            Edition.slot == slot,
        )
    )
    edition = existing_res.scalars().first()

    if edition and edition.status == "published" and not force:
        return edition

    if edition:
        await db.execute(delete(Story).where(Story.edition_id == edition.id))
        edition.status = "generating"
        edition.window_hours = win_hours
        edition.error_message = None
    else:
        edition = Edition(
            topic_id=topic.id,
            edition_date=target_date,
            slot=slot,
            window_hours=win_hours,
            status="generating",
        )
        db.add(edition)
    await db.flush()

    try:
        # Map source URLs to publisher display names
        src_res = await db.execute(select(Source).where(Source.topic_id == topic.id))
        source_name_map = {s.url: s.name for s in src_res.scalars().all() if s.name}

        # Fetch recent embedded articles for the topic
        since = now - timedelta(hours=win_hours)
        news_res = await db.execute(
            select(NewsItem)
            .where(
                NewsItem.topic_id == topic.id,
                NewsItem.last_seen_at >= since,
                NewsItem.embedding.is_not(None),
            )
            .order_by(NewsItem.last_seen_at.desc())
        )
        news_items = news_res.scalars().all()

        valid_items: List[NewsItem] = []
        raw_vectors: List[np.ndarray] = []
        for item in news_items:
            try:
                vec = np.array(item.embedding, dtype=np.float32)
                if vec.ndim == 1 and vec.size > 0:
                    valid_items.append(item)
                    raw_vectors.append(vec)
            except Exception:
                continue

        all_domains = {extract_domain(item.url) or extract_domain(item.source_url) for item in valid_items}
        all_domains.discard("")

        if len(valid_items) < 2:
            edition.article_count = len(valid_items)
            edition.source_count = len(all_domains)
            edition.story_count = 0
            edition.status = "published"
            edition.published_at = now
            edition.model_name = synth.model if synth.is_configured() else None
            await db.commit()
            await db.refresh(edition)
            return edition

        vectors_norm = normalize_vectors(np.stack(raw_vectors))
        item_by_id = {item.id: item for item in valid_items}
        id_to_vec = {item.id: vec for item, vec in zip(valid_items, vectors_norm)}

        raw_clusters = cluster_normalized_vectors(
            vectors_norm,
            [item.id for item in valid_items],
            min_similarity=settings.VISUALIZATION_SIMILARITY,
        )

        # Evaluate clusters for multi-source quality
        candidates: List[Dict[str, Any]] = []
        relaxed_candidates: List[Dict[str, Any]] = []

        for members in raw_clusters.values():
            arts = [item_by_id[m["id"]] for m in members if m["id"] in item_by_id]
            sim_map = {m["id"]: m["similarity"] for m in members}
            if len(arts) < settings.EDITION_MIN_ARTICLES:
                continue

            domains = {extract_domain(a.url) or extract_domain(a.source_url) for a in arts}
            domains.discard("")
            unique_sources = max(len(domains), 1)
            score = score_story_cluster(arts, unique_sources, now)
            member_vecs = np.stack([id_to_vec[a.id] for a in arts])
            centroid = compute_centroid(member_vecs)

            entry = {
                "articles": arts,
                "sim_map": sim_map,
                "unique_sources": unique_sources,
                "score": score,
                "centroid": centroid,
            }
            relaxed_candidates.append(entry)
            if unique_sources >= settings.EDITION_MIN_SOURCES:
                candidates.append(entry)

        chosen = candidates if candidates else relaxed_candidates
        chosen.sort(key=lambda c: c["score"], reverse=True)
        chosen = chosen[: settings.EDITION_MAX_STORIES]

        # Prepare timelines and synthesize stories concurrently (bounded semaphore)
        sem = asyncio.Semaphore(max(1, settings.LLM_MAX_CONCURRENCY))
        prepared: List[Dict[str, Any]] = []

        for rank, cand in enumerate(chosen, start=1):
            arts: List[NewsItem] = cand["articles"]
            sim_map: Dict[int, float] = cand["sim_map"]
            centroid: np.ndarray = cand["centroid"]

            prior_timeline = await _find_prior_timeline(db, topic.id, target_date, centroid)

            article_dicts: List[Dict[str, Any]] = []
            citations: List[Dict[str, Any]] = []
            lead_image: Optional[str] = None

            for art in sorted(arts, key=lambda a: sim_map.get(a.id, 0.0), reverse=True):
                publisher, domain = resolve_publisher(art, source_name_map)
                pub_iso = (
                    art.published_at.isoformat()
                    if art.published_at
                    else (art.first_seen_at.isoformat() if art.first_seen_at else None)
                )
                if not lead_image and art.image_url:
                    lead_image = art.image_url

                article_dicts.append(
                    {
                        "id": art.id,
                        "title": art.title,
                        "summary": art.summary,
                        "url": art.url,
                        "source_url": art.source_url,
                        "publisher": publisher,
                        "domain": domain,
                        "published_at": pub_iso,
                        "first_seen_at": art.first_seen_at.isoformat() if art.first_seen_at else None,
                        "similarity": sim_map.get(art.id, 0.0),
                    }
                )
                citations.append(
                    {
                        "news_id": art.id,
                        "title": art.title,
                        "url": art.url,
                        "source_url": art.source_url,
                        "publisher": publisher,
                        "domain": domain,
                        "published_at": pub_iso,
                        "image_url": art.image_url,
                    }
                )

            prepared.append(
                {
                    "rank": rank,
                    "cluster_key": make_cluster_key(topic.id, target_date, slot, [a.id for a in arts]),
                    "article_dicts": article_dicts,
                    "citations": citations,
                    "lead_image": lead_image,
                    "unique_sources": cand["unique_sources"],
                    "score": cand["score"],
                    "centroid": centroid,
                    "prior_timeline": prior_timeline,
                }
            )

        async def _synthesize_one(item: Dict[str, Any]) -> Dict[str, Any]:
            async with sem:
                return await synth.synthesize_story(
                    articles=item["article_dicts"],
                    topic_name=topic.name,
                    language=topic.language or "en",
                    prior_timeline=item["prior_timeline"],
                )

        synthesized_results = await asyncio.gather(*(_synthesize_one(item) for item in prepared))

        any_synthesized = False
        for item, synth_data in zip(prepared, synthesized_results):
            if synth_data.get("synthesized"):
                any_synthesized = True
            story = Story(
                edition_id=edition.id,
                topic_id=topic.id,
                rank=item["rank"],
                cluster_key=item["cluster_key"],
                headline=synth_data["headline"],
                short_summary=synth_data["short_summary"],
                category_tag=synth_data.get("category_tag"),
                talking_points=synth_data.get("talking_points") or [],
                perspectives=synth_data.get("perspectives") or [],
                background=synth_data.get("background"),
                quote=synth_data.get("quote"),
                timeline=item["prior_timeline"],
                citations=item["citations"],
                image_url=item["lead_image"],
                source_count=item["unique_sources"],
                article_count=len(item["citations"]),
                score=item["score"],
                is_developing=bool(item["prior_timeline"]),
                synthesized=bool(synth_data.get("synthesized")),
                centroid_embedding=item["centroid"].tolist(),
            )
            db.add(story)

        edition.article_count = len(valid_items)
        edition.source_count = len(all_domains)
        edition.story_count = len(prepared)
        edition.model_name = synth.model if any_synthesized else None
        edition.status = "published"
        edition.published_at = now
        await db.commit()
        await db.refresh(edition)

        logger.info(
            f"Published edition {edition.id} for topic '{topic.slug}' "
            f"({target_date} {slot}): {edition.story_count} stories from {edition.article_count} articles"
        )
        return edition

    except Exception as exc:
        logger.error(f"Failed generating edition for topic '{topic.slug}': {exc}")
        edition.status = "failed"
        edition.error_message = str(exc)[:1000]
        await db.commit()
        raise


async def publish_due_editions(
    db: AsyncSession,
    now_utc: Optional[datetime] = None,
    synthesizer: Optional[StorySynthesizer] = None,
) -> List[Edition]:
    """Check all topics and publish the currently due scheduled edition slot if missing."""
    edition_date, slot = get_due_slot(now_utc)
    topics_res = await db.execute(select(Topic).order_by(Topic.id.asc()))
    topics = topics_res.scalars().all()
    published: List[Edition] = []

    for topic in topics:
        existing_res = await db.execute(
            select(Edition).where(
                Edition.topic_id == topic.id,
                Edition.edition_date == edition_date,
                Edition.slot == slot,
                Edition.status == "published",
            )
        )
        if existing_res.scalars().first():
            continue
        try:
            ed = await generate_edition(
                db=db,
                topic=topic,
                edition_date=edition_date,
                slot=slot,
                force=False,
                synthesizer=synthesizer,
            )
            published.append(ed)
        except Exception as exc:
            logger.error(f"Scheduled edition failed for topic '{topic.slug}': {exc}")

    return published


def render_edition_rss(
    topic: Topic,
    edition: Edition,
    stories: List[Story],
    base_url: Optional[str] = None,
) -> str:
    """Render a published edition's synthesized stories as an RSS 2.0 XML feed."""
    root = (base_url or settings.PUBLIC_BASE_URL or "http://localhost").rstrip("/")
    channel_link = f"{root}/{topic.slug}/"
    pub_dt = edition.published_at or edition.created_at or datetime.now(timezone.utc)
    if pub_dt.tzinfo is None:
        pub_dt = pub_dt.replace(tzinfo=timezone.utc)

    items_xml: List[str] = []
    for story in stories:
        parts = [f"<p>{xml_escape(story.short_summary or '')}</p>"]
        if story.talking_points:
            bullets = "".join(f"<li>{xml_escape(str(p))}</li>" for p in story.talking_points)
            parts.append(f"<h4>Highlights</h4><ul>{bullets}</ul>")
        if story.perspectives:
            persp_items = "".join(
                f"<li><strong>{xml_escape(str(p.get('source', '')))}:</strong> {xml_escape(str(p.get('viewpoint', '')))}</li>"
                for p in story.perspectives
                if isinstance(p, dict)
            )
            if persp_items:
                parts.append(f"<h4>Perspectives</h4><ul>{persp_items}</ul>")
        if story.background:
            parts.append(f"<h4>Background</h4><p>{xml_escape(story.background)}</p>")
        if story.citations:
            src_links = "".join(
                f'<li><a href="{xml_escape(str(c.get("url", "")))}">{xml_escape(str(c.get("publisher", c.get("domain", ""))))}: {xml_escape(str(c.get("title", "")))}</a></li>'
                for c in story.citations
                if isinstance(c, dict) and c.get("url")
            )
            if src_links:
                parts.append(f"<h4>Sources ({story.source_count})</h4><ul>{src_links}</ul>")

        description_html = "".join(parts)
        story_link = f"{root}/{topic.slug}/story/{story.id}"
        guid = f"embird:{topic.slug}:{edition.edition_date.isoformat()}:{edition.slot}:{story.cluster_key or story.id}"
        category_xml = f"<category>{xml_escape(story.category_tag)}</category>" if story.category_tag else ""

        items_xml.append(
            "    <item>\n"
            f"      <title>{xml_escape(story.headline)}</title>\n"
            f"      <link>{xml_escape(story_link)}</link>\n"
            f"      <guid isPermaLink=\"false\">{xml_escape(guid)}</guid>\n"
            f"      <pubDate>{format_datetime(pub_dt)}</pubDate>\n"
            f"      {category_xml}\n"
            f"      <description><![CDATA[{description_html}]]></description>\n"
            "    </item>"
        )

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0">\n'
        "  <channel>\n"
        f"    <title>{xml_escape(f'EmBird — {topic.name}')}</title>\n"
        f"    <link>{xml_escape(channel_link)}</link>\n"
        f"    <description>{xml_escape(topic.description or f'Synthesized news briefing for {topic.name}')}</description>\n"
        f"    <language>{xml_escape(topic.language or 'en')}</language>\n"
        f"    <lastBuildDate>{format_datetime(pub_dt)}</lastBuildDate>\n"
        + "\n".join(items_xml)
        + "\n  </channel>\n"
        "</rss>\n"
    )


def compute_story_lens_scores(
    stories: List[Story],
    preference_vectors: List[PreferenceVector],
) -> Dict[int, Dict[int, float]]:
    """Compute cosine similarity between each Story centroid and each PreferenceVector.

    Returns {story_id: {preference_vector_id: similarity_in_0_1}}.
    """
    if not stories or not preference_vectors:
        return {}

    pv_vecs: List[Tuple[int, np.ndarray]] = []
    for pv in preference_vectors:
        if pv.embedding is None:
            continue
        try:
            vec = np.array(pv.embedding, dtype=np.float32)
            norm = float(np.linalg.norm(vec))
            if norm > 0:
                pv_vecs.append((pv.id, vec / norm))
        except Exception:
            continue

    if not pv_vecs:
        return {}

    scores: Dict[int, Dict[int, float]] = {}
    for story in stories:
        if story.centroid_embedding is None:
            continue
        try:
            s_vec = np.array(story.centroid_embedding, dtype=np.float32)
            s_norm = float(np.linalg.norm(s_vec))
            if s_norm == 0:
                continue
            s_unit = s_vec / s_norm
            story_map: Dict[int, float] = {}
            for pv_id, pv_unit in pv_vecs:
                if pv_unit.shape == s_unit.shape:
                    sim = float(np.clip(np.dot(s_unit, pv_unit), 0.0, 1.0))
                    story_map[pv_id] = round(sim, 4)
            if story_map:
                scores[story.id] = story_map
        except Exception:
            continue

    return scores


async def get_or_create_story_translations(
    db: AsyncSession,
    stories: List[Story],
    target_language: str,
    source_language: Optional[str] = None,
    synthesizer: Optional[StorySynthesizer] = None,
) -> Dict[int, StoryTranslation]:
    """Return cached or freshly translated StoryTranslation records for a list of stories."""
    target = (target_language or "").strip().lower()
    src = (source_language or "").strip().lower()
    if not stories or not target or target == src:
        return {}

    story_ids = [s.id for s in stories]
    cached_res = await db.execute(
        select(StoryTranslation).where(
            StoryTranslation.story_id.in_(story_ids),
            StoryTranslation.language == target,
        )
    )
    translations: Dict[int, StoryTranslation] = {
        tr.story_id: tr for tr in cached_res.scalars().all()
    }

    missing = [s for s in stories if s.id not in translations]
    if not missing:
        return translations

    synth = synthesizer or StorySynthesizer()
    if not synth.is_configured():
        return translations

    sem = asyncio.Semaphore(max(1, settings.LLM_MAX_CONCURRENCY))

    async def _translate_one(story: Story):
        async with sem:
            return story, await synth.translate_story(
                {
                    "headline": story.headline,
                    "short_summary": story.short_summary,
                    "category_tag": story.category_tag,
                    "talking_points": story.talking_points,
                    "perspectives": story.perspectives,
                    "background": story.background,
                    "quote": story.quote,
                },
                target_language=target,
            )

    results = await asyncio.gather(*(_translate_one(s) for s in missing))
    added = False
    for story, translated in results:
        if not translated:
            continue
        tr = StoryTranslation(
            story_id=story.id,
            language=target,
            headline=translated["headline"],
            short_summary=translated["short_summary"],
            category_tag=translated.get("category_tag"),
            talking_points=translated.get("talking_points") or [],
            perspectives=translated.get("perspectives") or [],
            background=translated.get("background"),
            quote=translated.get("quote"),
            model_name=synth.model,
        )
        db.add(tr)
        translations[story.id] = tr
        added = True

    if added:
        await db.commit()

    return translations

