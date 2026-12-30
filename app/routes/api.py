"""API routes for EmBird (topics, PostgreSQL sources, news, clusters, UMAP, feed sync, and editions)."""
from datetime import date, datetime, timedelta
import logging
from typing import Dict, List, Optional

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.edition import (
    Edition,
    EditionDetailResponse,
    EditionGenerateRequest,
    EditionSummaryResponse,
    Story,
    StoryPerspective,
    StoryQuote,
    StoryResponse,
)
from app.models.news import (
    NewsClusters,
    NewsItem,
    NewsItemResponse,
    NewsItemSimilarity,
    NewsUMAP,
)
from app.models.preference_vector import (
    PreferenceVector,
    PreferenceVectorCreate,
    PreferenceVectorResponse,
)
from app.models.source import Source, SourceCreate, SourceResponse, SourceUpdate
from app.models.topic import Topic, TopicCreate, TopicResponse, TopicUpdate
from app.services.auth import create_access_token, require_admin, verify_admin_credentials
from app.services.db import get_all_topics, get_db
from app.services.edition_service import (
    compute_story_lens_scores,
    generate_edition,
    get_or_create_story_translations,
    render_edition_rss,
)
from app.services.embedding import EmbeddingService, get_embedding_service
from app.services.faiss_service import get_faiss_service
from app.services.feed_sync import sync_feeds_from_directory
from app.services.stop_words import SUPPORTED_LANGUAGES
from app.services.visualization import generate_clusters, generate_umap_visualization

logger = logging.getLogger(__name__)

router = APIRouter(tags=["api"])


async def _resolve_topic(topic_slug: str, db: AsyncSession) -> Topic:
    """Resolve a topic slug to a Topic object."""
    result = await db.execute(select(Topic).filter(Topic.slug == topic_slug))
    topic = result.scalars().first()
    if not topic:
        raise HTTPException(status_code=404, detail=f"Topic '{topic_slug}' not found")
    return topic


def _apply_translation_to_model(story_model: StoryResponse, tr) -> StoryResponse:
    """Overlay translated fields onto a StoryResponse model."""
    perspectives = (
        [
            p if isinstance(p, StoryPerspective) else StoryPerspective.model_validate(p)
            for p in tr.perspectives
        ]
        if tr.perspectives
        else story_model.perspectives
    )
    quote = story_model.quote
    if tr.quote is not None:
        quote = tr.quote if isinstance(tr.quote, StoryQuote) else StoryQuote.model_validate(tr.quote)

    return story_model.model_copy(
        update={
            "headline": tr.headline,
            "short_summary": tr.short_summary,
            "category_tag": tr.category_tag or story_model.category_tag,
            "talking_points": tr.talking_points or story_model.talking_points,
            "perspectives": perspectives,
            "background": tr.background if tr.background is not None else story_model.background,
            "quote": quote,
            "translated_to": tr.language,
        }
    )


async def _build_edition_detail(
    db: AsyncSession,
    topic: Topic,
    edition: Edition,
    lens_id: Optional[int] = None,
    lang: Optional[str] = None,
) -> EditionDetailResponse:
    stories_res = await db.execute(
        select(Story)
        .where(Story.edition_id == edition.id)
        .order_by(Story.rank.asc())
    )
    stories = stories_res.scalars().all()

    # Load topic preference vectors ("Lenses") for semantic affinity badges & optional re-ranking
    pv_res = await db.execute(
        select(PreferenceVector).where(
            PreferenceVector.topic_id == topic.id,
            PreferenceVector.embedding.is_not(None),
        )
    )
    pvs = pv_res.scalars().all()
    pv_by_id = {pv.id: pv for pv in pvs}

    active_lens = pv_by_id.get(lens_id) if lens_id is not None else None
    if lens_id is not None and active_lens is None:
        raise HTTPException(status_code=404, detail=f"Lens {lens_id} not found for topic '{topic.slug}'")

    lens_score_matrix = compute_story_lens_scores(stories, pvs)

    # Optional cached cross-language translation
    requested_lang = (lang or "").strip().lower()
    if requested_lang and requested_lang not in SUPPORTED_LANGUAGES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported language '{requested_lang}'. Supported: {', '.join(SUPPORTED_LANGUAGES.keys())}",
        )
    translations = {}
    if requested_lang and requested_lang != (topic.language or "en"):
        translations = await get_or_create_story_translations(
            db=db,
            stories=stories,
            target_language=requested_lang,
            source_language=topic.language or "en",
        )

    story_models: List[StoryResponse] = []
    for s in stories:
        model = StoryResponse.model_validate(s)
        per_story_scores = lens_score_matrix.get(s.id, {})
        matches = {
            pv_by_id[pv_id].title: round(score, 3)
            for pv_id, score in per_story_scores.items()
            if pv_id in pv_by_id and score >= 0.35
        }
        active_score = per_story_scores.get(active_lens.id) if active_lens else None
        model = model.model_copy(
            update={
                "lens_matches": matches,
                "lens_score": round(active_score, 3) if active_score is not None else None,
            }
        )
        if s.id in translations:
            model = _apply_translation_to_model(model, translations[s.id])
        story_models.append(model)

    if active_lens is not None:
        story_models.sort(
            key=lambda m: (m.lens_score if m.lens_score is not None else -1.0, -m.rank),
            reverse=True,
        )

    any_translated = any(m.translated_to for m in story_models)

    return EditionDetailResponse(
        id=edition.id,
        topic_id=edition.topic_id,
        topic_slug=topic.slug,
        topic_name=topic.name,
        language=topic.language,
        active_lens_id=active_lens.id if active_lens else None,
        active_lens_title=active_lens.title if active_lens else None,
        translated_to=requested_lang if any_translated else None,
        edition_date=edition.edition_date,
        slot=edition.slot,
        window_hours=edition.window_hours,
        status=edition.status,
        article_count=edition.article_count,
        source_count=edition.source_count,
        story_count=edition.story_count,
        model_name=edition.model_name,
        published_at=edition.published_at,
        created_at=edition.created_at,
        stories=story_models,
    )


# ---- Auth Endpoints ----


class LoginRequest(BaseModel):
    username: str
    password: str


@router.post("/auth/login")
async def login(credentials: LoginRequest):
    """Authenticate with admin credentials and issue a signed HMAC-SHA256 bearer token."""
    if verify_admin_credentials(credentials.username, credentials.password):
        token = create_access_token(subject=credentials.username)
        return {
            "token": token,
            "token_type": "bearer",
            "expires_in": settings.AUTH_TOKEN_TTL_SECONDS,
        }
    raise HTTPException(status_code=401, detail="Invalid credentials")


@router.get("/auth/me")
async def auth_me(admin: dict = Depends(require_admin)):
    """Verify current admin token validity."""
    return {"authenticated": True, "subject": admin.get("sub"), "role": admin.get("role")}


@router.get("/health")
async def health_check():
    """Health check endpoint for container orchestration."""
    return {"status": "healthy"}


@router.get("/languages")
async def list_languages():
    """List supported languages for topics."""
    return [{"code": code, "name": name} for code, name in SUPPORTED_LANGUAGES.items()]


# ---- Declarative Feed Pack Sync ----


@router.post("/feeds/sync")
async def sync_feeds(
    prune: bool = Query(False, description="Disable sources not present in feed pack files"),
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    """Sync topics and RSS sources from declarative YAML/JSON feed packs."""
    try:
        stats = await sync_feeds_from_directory(db, prune=prune)
        return {"status": "ok", **stats}
    except Exception as exc:
        logger.error(f"Feed sync failed: {exc}")
        raise HTTPException(status_code=500, detail=str(exc))


# ---- Topic Endpoints ----


@router.get("/topics", response_model=List[TopicResponse])
async def list_topics(db: AsyncSession = Depends(get_db)):
    """List all topics."""
    return await get_all_topics(db)


@router.post("/topics", response_model=TopicResponse)
async def create_topic(
    topic_data: TopicCreate,
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    """Create a new topic (persisting name, slug, description, and language)."""
    if not settings.ENABLE_TOPIC_MANAGEMENT:
        raise HTTPException(status_code=403, detail="Topic management is disabled")
    try:
        topic = Topic(
            name=topic_data.name,
            slug=topic_data.slug,
            description=topic_data.description,
            language=topic_data.language,
        )
        db.add(topic)
        await db.commit()
        await db.refresh(topic)
        return topic
    except Exception as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/topics/{topic_slug}", response_model=TopicResponse)
async def get_topic(topic_slug: str, db: AsyncSession = Depends(get_db)):
    """Get a topic by slug."""
    return await _resolve_topic(topic_slug, db)


@router.put("/topics/{topic_slug}", response_model=TopicResponse)
async def update_topic(
    topic_slug: str,
    topic_data: TopicUpdate,
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    """Update a topic's name, description, and/or language."""
    if not settings.ENABLE_TOPIC_MANAGEMENT:
        raise HTTPException(status_code=403, detail="Topic management is disabled")
    topic = await _resolve_topic(topic_slug, db)
    if topic_data.name is not None:
        topic.name = topic_data.name
    if topic_data.description is not None:
        topic.description = topic_data.description
    if topic_data.language is not None:
        topic.language = topic_data.language
    await db.commit()
    await db.refresh(topic)
    return topic


@router.delete("/topics/{topic_slug}")
async def delete_topic(
    topic_slug: str,
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    """Delete a topic and all associated PostgreSQL data (sources, news, editions, stories, vectors)."""
    if not settings.ENABLE_TOPIC_MANAGEMENT:
        raise HTTPException(status_code=403, detail="Topic management is disabled")
    if topic_slug == settings.DEFAULT_TOPIC_SLUG:
        raise HTTPException(status_code=400, detail="Cannot delete the default topic")

    topic = await _resolve_topic(topic_slug, db)

    await db.execute(delete(Story).where(Story.topic_id == topic.id))
    await db.execute(delete(Edition).where(Edition.topic_id == topic.id))
    await db.execute(delete(Source).where(Source.topic_id == topic.id))
    await db.execute(delete(NewsItem).where(NewsItem.topic_id == topic.id))
    await db.execute(delete(PreferenceVector).where(PreferenceVector.topic_id == topic.id))
    await db.execute(delete(NewsClusters).where(NewsClusters.topic_id == topic.id))
    await db.execute(delete(NewsUMAP).where(NewsUMAP.topic_id == topic.id))
    await db.delete(topic)
    await db.commit()

    return {"deleted": True}


# ---- Topic-scoped Source (URL) Endpoints (PostgreSQL-backed) ----


@router.get("/{topic_slug}/urls", response_model=List[SourceResponse])
async def get_urls(topic_slug: str, db: AsyncSession = Depends(get_db)):
    """Get all sources (URLs) for a topic."""
    topic = await _resolve_topic(topic_slug, db)
    res = await db.execute(
        select(Source).where(Source.topic_id == topic.id).order_by(Source.id.desc())
    )
    return res.scalars().all()


@router.post("/{topic_slug}/urls", response_model=SourceResponse)
async def create_url(
    topic_slug: str,
    url: SourceCreate,
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    """Create a new source (URL) for a topic."""
    if not settings.ENABLE_URL_MANAGEMENT:
        raise HTTPException(status_code=403, detail="URL management is disabled")
    topic = await _resolve_topic(topic_slug, db)
    try:
        source = Source(
            topic_id=topic.id,
            url=url.url,
            type=url.type,
            name=url.name,
            language=url.language,
            enabled=url.enabled,
            scrape_full_text=url.scrape_full_text,
        )
        db.add(source)
        await db.commit()
        await db.refresh(source)
        return source
    except Exception as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/{topic_slug}/urls/{url_id}", response_model=SourceResponse)
async def get_url(topic_slug: str, url_id: int, db: AsyncSession = Depends(get_db)):
    """Get a source by ID."""
    topic = await _resolve_topic(topic_slug, db)
    res = await db.execute(
        select(Source).where(Source.id == url_id, Source.topic_id == topic.id)
    )
    source = res.scalars().first()
    if not source:
        raise HTTPException(status_code=404, detail="URL not found")
    return source


@router.put("/{topic_slug}/urls/{url_id}", response_model=SourceResponse)
async def update_url(
    topic_slug: str,
    url_id: int,
    update_data: SourceUpdate,
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    """Update source metadata or crawl settings."""
    if not settings.ENABLE_URL_MANAGEMENT:
        raise HTTPException(status_code=403, detail="URL management is disabled")
    topic = await _resolve_topic(topic_slug, db)
    res = await db.execute(
        select(Source).where(Source.id == url_id, Source.topic_id == topic.id)
    )
    source = res.scalars().first()
    if not source:
        raise HTTPException(status_code=404, detail="URL not found")

    for field in ("name", "type", "language", "enabled", "scrape_full_text"):
        val = getattr(update_data, field)
        if val is not None:
            setattr(source, field, val)
    await db.commit()
    await db.refresh(source)
    return source


@router.delete("/{topic_slug}/urls/{url_id}", response_model=bool)
async def delete_url(
    topic_slug: str,
    url_id: int,
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    """Delete a source by ID."""
    if not settings.ENABLE_URL_MANAGEMENT:
        raise HTTPException(status_code=403, detail="URL management is disabled")
    topic = await _resolve_topic(topic_slug, db)
    res = await db.execute(
        select(Source).where(Source.id == url_id, Source.topic_id == topic.id)
    )
    source = res.scalars().first()
    if not source:
        raise HTTPException(status_code=404, detail="URL not found")
    await db.delete(source)
    await db.commit()
    return True


# ---- Phase 2: Scheduled Editions, Synthesized Stories & RSS/JSON Feeds ----


@router.get("/{topic_slug}/editions", response_model=List[EditionSummaryResponse])
async def list_editions(
    topic_slug: str,
    limit: int = Query(30, ge=1, le=365),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """List published editions for a topic (newest first, supporting Time Travel)."""
    topic = await _resolve_topic(topic_slug, db)
    res = await db.execute(
        select(Edition)
        .where(Edition.topic_id == topic.id, Edition.status == "published")
        .order_by(Edition.edition_date.desc(), Edition.published_at.desc(), Edition.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return res.scalars().all()


@router.get("/{topic_slug}/editions/latest", response_model=EditionDetailResponse)
async def get_latest_edition(
    topic_slug: str,
    lens_id: Optional[int] = Query(None, description="Optional Preference Vector ID to re-rank stories"),
    lang: Optional[str] = Query(None, description="Optional target language code for cached LLM translation"),
    db: AsyncSession = Depends(get_db),
):
    """Get the latest published edition with all synthesized stories for a topic."""
    topic = await _resolve_topic(topic_slug, db)
    res = await db.execute(
        select(Edition)
        .where(Edition.topic_id == topic.id, Edition.status == "published")
        .order_by(Edition.edition_date.desc(), Edition.published_at.desc(), Edition.id.desc())
        .limit(1)
    )
    edition = res.scalars().first()
    if not edition:
        raise HTTPException(status_code=404, detail=f"No published edition found for topic '{topic_slug}'")
    return await _build_edition_detail(db, topic, edition, lens_id=lens_id, lang=lang)


@router.get("/{topic_slug}/editions/{edition_date}", response_model=EditionDetailResponse)
async def get_edition_by_date(
    topic_slug: str,
    edition_date: date,
    slot: Optional[str] = Query(None, description="Optional edition slot (e.g. 'daily', '06:00', '18:00')"),
    lens_id: Optional[int] = Query(None, description="Optional Preference Vector ID to re-rank stories"),
    lang: Optional[str] = Query(None, description="Optional target language code for cached LLM translation"),
    db: AsyncSession = Depends(get_db),
):
    """Get a published edition for a specific calendar date (Time Travel)."""
    topic = await _resolve_topic(topic_slug, db)
    stmt = select(Edition).where(
        Edition.topic_id == topic.id,
        Edition.edition_date == edition_date,
        Edition.status == "published",
    )
    if slot:
        stmt = stmt.where(Edition.slot == slot)
    stmt = stmt.order_by(Edition.published_at.desc(), Edition.id.desc()).limit(1)
    res = await db.execute(stmt)
    edition = res.scalars().first()
    if not edition:
        raise HTTPException(
            status_code=404,
            detail=f"No published edition found for topic '{topic_slug}' on {edition_date.isoformat()}",
        )
    return await _build_edition_detail(db, topic, edition, lens_id=lens_id, lang=lang)


@router.get("/{topic_slug}/stories/{story_id}", response_model=StoryResponse)
async def get_story(
    topic_slug: str,
    story_id: int,
    lang: Optional[str] = Query(None, description="Optional target language code for cached LLM translation"),
    db: AsyncSession = Depends(get_db),
):
    """Get a single synthesized story by ID within a topic."""
    topic = await _resolve_topic(topic_slug, db)
    res = await db.execute(
        select(Story).where(Story.id == story_id, Story.topic_id == topic.id)
    )
    story = res.scalars().first()
    if not story:
        raise HTTPException(status_code=404, detail="Story not found")

    model = StoryResponse.model_validate(story)
    requested_lang = (lang or "").strip().lower()
    if requested_lang:
        if requested_lang not in SUPPORTED_LANGUAGES:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported language '{requested_lang}'. Supported: {', '.join(SUPPORTED_LANGUAGES.keys())}",
            )
        if requested_lang != (topic.language or "en"):
            translations = await get_or_create_story_translations(
                db=db,
                stories=[story],
                target_language=requested_lang,
                source_language=topic.language or "en",
            )
            if story.id in translations:
                model = _apply_translation_to_model(model, translations[story.id])

    return model


@router.post("/{topic_slug}/editions/generate", response_model=EditionDetailResponse)
async def trigger_edition_generation(
    topic_slug: str,
    payload: Optional[EditionGenerateRequest] = None,
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    """Manually trigger (or regenerate) a synthesized edition for a topic."""
    topic = await _resolve_topic(topic_slug, db)
    req = payload or EditionGenerateRequest()
    try:
        edition = await generate_edition(
            db=db,
            topic=topic,
            edition_date=req.edition_date,
            slot=req.slot,
            window_hours=req.window_hours,
            force=req.force,
        )
        return await _build_edition_detail(db, topic, edition)
    except Exception as exc:
        logger.error(f"Manual edition generation failed for '{topic_slug}': {exc}")
        raise HTTPException(status_code=500, detail=str(exc))


@router.get("/{topic_slug}/edition.json", response_model=EditionDetailResponse)
async def get_public_edition_json(
    topic_slug: str,
    lens_id: Optional[int] = Query(None),
    lang: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Public JSON snapshot of the latest edition (Kagi Kite JSON style)."""
    return await get_latest_edition(topic_slug=topic_slug, lens_id=lens_id, lang=lang, db=db)


@router.get("/{topic_slug}/feed.xml")
async def get_edition_rss_feed(
    topic_slug: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Per-topic RSS 2.0 XML feed of the latest synthesized edition."""
    topic = await _resolve_topic(topic_slug, db)
    res = await db.execute(
        select(Edition)
        .where(Edition.topic_id == topic.id, Edition.status == "published")
        .order_by(Edition.edition_date.desc(), Edition.published_at.desc(), Edition.id.desc())
        .limit(1)
    )
    edition = res.scalars().first()
    if not edition:
        raise HTTPException(status_code=404, detail=f"No published edition found for topic '{topic_slug}'")

    stories_res = await db.execute(
        select(Story)
        .where(Story.edition_id == edition.id)
        .order_by(Story.rank.asc())
    )
    stories = stories_res.scalars().all()
    base_url = settings.PUBLIC_BASE_URL or str(request.base_url).rstrip("/")
    xml_body = render_edition_rss(topic, edition, stories, base_url=base_url)
    return Response(content=xml_body, media_type="application/rss+xml; charset=utf-8")


# ---- Topic-scoped News Endpoints ----


@router.get("/{topic_slug}/news", response_model=List[NewsItemResponse])
async def get_news(
    topic_slug: str,
    db: AsyncSession = Depends(get_db),
    source_url: Optional[str] = None,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    """Get news items for a topic."""
    topic = await _resolve_topic(topic_slug, db)
    query = select(NewsItem).filter(
        NewsItem.topic_id == topic.id
    ).order_by(NewsItem.last_seen_at.desc())

    if source_url:
        query = query.filter(NewsItem.source_url == source_url)

    query = query.limit(limit).offset(offset)
    result = await db.execute(query)
    return result.scalars().all()


@router.get("/{topic_slug}/news/search", response_model=List[NewsItemSimilarity])
async def search_news(
    topic_slug: str,
    query: str,
    db: AsyncSession = Depends(get_db),
    embedding_service: EmbeddingService = Depends(get_embedding_service),
    source_url: Optional[str] = None,
    limit: int = Query(10, ge=1, le=100),
):
    """Search news items by semantic similarity within a topic."""
    topic = await _resolve_topic(topic_slug, db)

    if not query or not query.strip():
        raise HTTPException(status_code=422, detail="Search query cannot be empty")

    query = query.strip()

    try:
        if not embedding_service.is_configured():
            raise HTTPException(status_code=422, detail="Embedding provider is not configured")

        query_embedding = await embedding_service.get_embedding(query, input_type="search_query")

        if not query_embedding:
            raise HTTPException(status_code=422, detail="Failed to generate embedding")

        faiss_service = get_faiss_service()

        faiss_limit = limit * 5 if source_url else limit
        similar_items = await faiss_service.search_similar(
            db,
            np.array(query_embedding, dtype=np.float32),
            k=faiss_limit,
            min_similarity=0.5,
            topic_id=topic.id,
        )

        if similar_items:
            item_ids = [item_id for item_id, _ in similar_items]
            stmt = select(NewsItem).filter(NewsItem.id.in_(item_ids), NewsItem.topic_id == topic.id)
            if source_url:
                stmt = stmt.filter(NewsItem.source_url == source_url)
            result = await db.execute(stmt)
            db_items = {item.id: item for item in result.scalars().all()}

            news_items = []
            for item_id, similarity in similar_items:
                if item_id in db_items:
                    db_item = db_items[item_id]
                    item_data = {
                        "id": db_item.id,
                        "title": db_item.title,
                        "summary": db_item.summary,
                        "url": db_item.url,
                        "source_url": db_item.source_url,
                        "published_at": db_item.published_at,
                        "image_url": db_item.image_url,
                        "author": db_item.author,
                        "first_seen_at": db_item.first_seen_at,
                        "last_seen_at": db_item.last_seen_at,
                        "hit_count": db_item.hit_count,
                        "created_at": db_item.created_at,
                        "updated_at": db_item.updated_at,
                        "similarity": similarity,
                    }
                    news_items.append(NewsItemSimilarity.model_validate(item_data))

            if news_items:
                return news_items[:limit]

        # Fallback to database pgvector cosine search
        vector_str = f"[{','.join(str(x) for x in query_embedding)}]"
        source_filter_sql = "AND source_url = :source_url" if source_url else ""
        dim = settings.VECTOR_DIMENSIONS

        stmt = text(f"""
            SELECT
                id, title, summary, url, source_url,
                published_at, image_url, author,
                first_seen_at, last_seen_at, hit_count,
                created_at, updated_at,
                cosine_distance(embedding, cast(:vector as vector({dim}))) as distance
            FROM news
            WHERE embedding IS NOT NULL AND topic_id = :topic_id {source_filter_sql}
            ORDER BY cosine_distance(embedding, cast(:vector as vector({dim})))
            LIMIT :limit
        """)

        params = {
            "vector": vector_str,
            "topic_id": topic.id,
            "limit": limit,
        }
        if source_url:
            params["source_url"] = source_url

        result = await db.execute(stmt, params)

        news_items = []
        for row in result:
            item_data = {
                "id": row.id,
                "title": row.title,
                "summary": row.summary,
                "url": row.url,
                "source_url": row.source_url,
                "published_at": row.published_at,
                "image_url": row.image_url,
                "author": row.author,
                "first_seen_at": row.first_seen_at,
                "last_seen_at": row.last_seen_at,
                "hit_count": row.hit_count,
                "created_at": row.created_at,
                "updated_at": row.updated_at,
                "similarity": (1.0 - float(row.distance)) / 2.0,
            }
            news_items.append(NewsItemSimilarity.model_validate(item_data))

        return news_items

    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"Search error: {exc}")
        raise HTTPException(status_code=422, detail=str(exc))


@router.get("/{topic_slug}/news/clusters", response_model=Dict[str, Dict])
async def get_news_clusters(topic_slug: str, db: AsyncSession = Depends(get_db)):
    """Get clustered news items for a topic."""
    topic = await _resolve_topic(topic_slug, db)

    try:
        result = await db.execute(
            select(NewsClusters).filter(
                NewsClusters.topic_id == topic.id,
                NewsClusters.hours == settings.VISUALIZATION_TIME_RANGE,
                NewsClusters.min_similarity == settings.VISUALIZATION_SIMILARITY,
            ).order_by(NewsClusters.created_at.desc())
        )
        clusters = result.scalars().first()

        if clusters:
            cluster_data = clusters.clusters
        else:
            cluster_data = await generate_clusters(
                db,
                settings.VISUALIZATION_TIME_RANGE,
                settings.VISUALIZATION_SIMILARITY,
                topic_id=topic.id,
                language=topic.language or "en",
            )

            stmt = pg_insert(NewsClusters).values(
                topic_id=topic.id,
                hours=settings.VISUALIZATION_TIME_RANGE,
                min_similarity=settings.VISUALIZATION_SIMILARITY,
                clusters=cluster_data,
                created_at=func.now(),
            ).on_conflict_do_update(
                constraint="uix_topic_hours_similarity",
                set_=dict(clusters=cluster_data, created_at=func.now()),
            )
            await db.execute(stmt)
            await db.commit()

        def _serialize_article(item):
            if isinstance(item, dict):
                item_dict = {
                    "id": item.get("id", 0),
                    "title": item.get("title", ""),
                    "summary": item.get("summary", None),
                    "url": item.get("url", ""),
                    "source_url": item.get("source_url", ""),
                    "published_at": item.get("published_at", None),
                    "image_url": item.get("image_url", None),
                    "author": item.get("author", None),
                    "similarity": item.get("similarity", 0.0),
                    "hit_count": item.get("hit_count", 1),
                }
                for field in ("first_seen_at", "last_seen_at", "created_at", "updated_at"):
                    val = item.get(field)
                    if val:
                        item_dict[field] = val.isoformat() if hasattr(val, "isoformat") else val
                    else:
                        item_dict[field] = datetime.now().isoformat()
            else:
                item_dict = {
                    "id": item.id,
                    "title": item.title,
                    "summary": item.summary,
                    "url": item.url,
                    "source_url": item.source_url,
                    "published_at": item.published_at.isoformat() if getattr(item, "published_at", None) else None,
                    "image_url": getattr(item, "image_url", None),
                    "author": getattr(item, "author", None),
                    "similarity": item.similarity,
                    "first_seen_at": item.first_seen_at.isoformat() if hasattr(item.first_seen_at, "isoformat") else item.first_seen_at,
                    "last_seen_at": item.last_seen_at.isoformat() if hasattr(item.last_seen_at, "isoformat") else item.last_seen_at,
                    "hit_count": item.hit_count,
                    "created_at": item.created_at.isoformat() if hasattr(item.created_at, "isoformat") else item.created_at,
                    "updated_at": item.updated_at.isoformat() if hasattr(item.updated_at, "isoformat") else item.updated_at,
                }
            return item_dict

        def _serialize_subclusters(subclusters):
            if not subclusters:
                return None
            result_list = []
            for sub in subclusters:
                serialized_sub = {
                    "name": sub.get("name", "Subtopic"),
                    "articles": [_serialize_article(a) for a in sub.get("articles", [])],
                }
                child_subs = sub.get("subclusters")
                serialized_sub["subclusters"] = _serialize_subclusters(child_subs) if child_subs else None
                result_list.append(serialized_sub)
            return result_list

        serialized_clusters = {}
        for cluster_id, cluster_info in cluster_data.items():
            if isinstance(cluster_info, dict) and "articles" in cluster_info:
                cluster_name = cluster_info.get("name", f"Cluster {cluster_id}")
                items = cluster_info["articles"]
                subclusters = cluster_info.get("subclusters")
            else:
                cluster_name = f"Cluster {cluster_id}"
                items = cluster_info
                subclusters = None

            cluster_result = {
                "name": cluster_name,
                "articles": [_serialize_article(item) for item in items],
            }
            if subclusters:
                cluster_result["subclusters"] = _serialize_subclusters(subclusters)
            serialized_clusters[str(cluster_id)] = cluster_result

        return serialized_clusters

    except Exception as exc:
        logger.error(f"Clustering error: {exc}")
        raise HTTPException(status_code=500, detail=str(exc))


@router.get("/{topic_slug}/news/umap", response_model=List[dict])
async def get_news_umap(topic_slug: str, db: AsyncSession = Depends(get_db)):
    """Get UMAP visualization data for a topic."""
    topic = await _resolve_topic(topic_slug, db)

    try:
        result = await db.execute(
            select(NewsUMAP).filter(
                NewsUMAP.topic_id == topic.id,
                NewsUMAP.hours == settings.VISUALIZATION_TIME_RANGE,
                NewsUMAP.min_similarity == settings.VISUALIZATION_SIMILARITY,
            ).order_by(NewsUMAP.created_at.desc())
        )
        umap_data = result.scalars().first()

        if umap_data:
            return umap_data.visualization

        return await generate_umap_visualization(
            db,
            settings.VISUALIZATION_TIME_RANGE,
            settings.VISUALIZATION_SIMILARITY,
            topic_id=topic.id,
            language=topic.language or "en",
        )

    except Exception as exc:
        logger.error(f"UMAP visualization error: {exc}")
        raise HTTPException(status_code=500, detail=str(exc))


@router.get("/{topic_slug}/news/stats")
async def get_news_stats(topic_slug: str, db: AsyncSession = Depends(get_db)):
    """Get system statistics for a topic."""
    topic = await _resolve_topic(topic_slug, db)

    try:
        now = datetime.utcnow()
        h24 = now - timedelta(hours=24)
        h48 = now - timedelta(hours=48)

        total_result = await db.execute(select(func.count(NewsItem.id)).filter(NewsItem.topic_id == topic.id))
        total_articles = total_result.scalar() or 0

        r24 = await db.execute(select(func.count(NewsItem.id)).filter(NewsItem.topic_id == topic.id, NewsItem.created_at >= h24))
        articles_24h = r24.scalar() or 0

        r48 = await db.execute(select(func.count(NewsItem.id)).filter(NewsItem.topic_id == topic.id, NewsItem.created_at >= h48))
        articles_48h = r48.scalar() or 0

        src_result = await db.execute(select(func.count(func.distinct(NewsItem.source_url))).filter(NewsItem.topic_id == topic.id))
        unique_sources = src_result.scalar() or 0

        trending_result = await db.execute(
            select(func.count(NewsItem.id)).filter(NewsItem.topic_id == topic.id, NewsItem.hit_count > 1)
        )
        trending_count = trending_result.scalar() or 0

        avg_hits_result = await db.execute(select(func.avg(NewsItem.hit_count)).filter(NewsItem.topic_id == topic.id))
        avg_hit_count = round(float(avg_hits_result.scalar() or 1), 2)

        timeline_stmt = text("""
            SELECT
                date_trunc('hour', created_at) as hour,
                count(*) as count
            FROM news
            WHERE created_at >= :since AND topic_id = :topic_id
            GROUP BY date_trunc('hour', created_at)
            ORDER BY hour ASC
        """)
        timeline_result = await db.execute(timeline_stmt, {"since": h48, "topic_id": topic.id})
        activity_timeline = [
            {"hour": row.hour.isoformat(), "count": row.count}
            for row in timeline_result
        ]

        lifespan_stmt = text("""
            SELECT
                CASE
                    WHEN extract(epoch from (last_seen_at - first_seen_at)) / 3600 < 1 THEN '<1h'
                    WHEN extract(epoch from (last_seen_at - first_seen_at)) / 3600 < 6 THEN '1-6h'
                    WHEN extract(epoch from (last_seen_at - first_seen_at)) / 3600 < 12 THEN '6-12h'
                    WHEN extract(epoch from (last_seen_at - first_seen_at)) / 3600 < 24 THEN '12-24h'
                    WHEN extract(epoch from (last_seen_at - first_seen_at)) / 3600 < 48 THEN '1-2d'
                    ELSE '2d+'
                END as bucket,
                count(*) as count
            FROM news
            WHERE created_at >= :since AND topic_id = :topic_id
            GROUP BY bucket
            ORDER BY min(extract(epoch from (last_seen_at - first_seen_at)))
        """)
        lifespan_result = await db.execute(lifespan_stmt, {"since": h48, "topic_id": topic.id})
        lifespan_distribution = [
            {"bucket": row.bucket, "count": row.count}
            for row in lifespan_result
        ]

        newest_result = await db.execute(
            select(NewsItem.created_at).filter(NewsItem.topic_id == topic.id).order_by(NewsItem.created_at.desc()).limit(1)
        )
        newest_article = newest_result.scalar()

        oldest_recent_result = await db.execute(
            select(NewsItem.created_at).filter(NewsItem.topic_id == topic.id, NewsItem.created_at >= h48).order_by(NewsItem.created_at.asc()).limit(1)
        )
        oldest_recent = oldest_recent_result.scalar()

        cluster_result = await db.execute(
            select(NewsClusters).filter(NewsClusters.topic_id == topic.id).order_by(NewsClusters.created_at.desc()).limit(1)
        )
        cluster_row = cluster_result.scalars().first()
        cluster_info = None
        if cluster_row:
            cluster_data_raw = cluster_row.clusters or {}
            total_clustered = sum(
                len(c.get("articles", [])) if isinstance(c, dict) else 0
                for c in cluster_data_raw.values()
            )
            cluster_info = {
                "generated_at": cluster_row.created_at.isoformat() if cluster_row.created_at else None,
                "num_clusters": len(cluster_data_raw),
                "total_articles_clustered": total_clustered,
                "hours": cluster_row.hours,
                "min_similarity": cluster_row.min_similarity,
            }

        top_sources_stmt = text("""
            SELECT source_url, count(*) as count
            FROM news
            WHERE created_at >= :since AND topic_id = :topic_id
            GROUP BY source_url
            ORDER BY count DESC
            LIMIT 10
        """)
        top_sources_result = await db.execute(top_sources_stmt, {"since": h48, "topic_id": topic.id})
        top_sources = [
            {"source_url": row.source_url, "count": row.count}
            for row in top_sources_result
        ]

        edition_count_res = await db.execute(
            select(func.count(Edition.id)).where(Edition.topic_id == topic.id, Edition.status == "published")
        )
        editions_published = edition_count_res.scalar() or 0

        return {
            "topic": {"id": topic.id, "name": topic.name, "slug": topic.slug},
            "total_articles": total_articles,
            "articles_24h": articles_24h,
            "articles_48h": articles_48h,
            "unique_sources": unique_sources,
            "trending_count": trending_count,
            "avg_hit_count": avg_hit_count,
            "newest_article_at": newest_article.isoformat() if newest_article else None,
            "oldest_recent_at": oldest_recent.isoformat() if oldest_recent else None,
            "activity_timeline": activity_timeline,
            "lifespan_distribution": lifespan_distribution,
            "cluster_info": cluster_info,
            "top_sources": top_sources,
            "editions_published": editions_published,
        }

    except Exception as exc:
        logger.error(f"Stats error: {exc}")
        raise HTTPException(status_code=500, detail=str(exc))


@router.get("/{topic_slug}/news/trending", response_model=List[NewsItemResponse])
async def get_trending_news(
    topic_slug: str,
    db: AsyncSession = Depends(get_db),
    limit: int = Query(10, ge=1, le=100),
    hours: int = Query(24, ge=1, le=168),
):
    """Get trending news items for a topic."""
    topic = await _resolve_topic(topic_slug, db)

    time_filter = func.now() - func.make_interval(0, 0, 0, 0, hours, 0, 0)

    query = select(NewsItem).filter(
        NewsItem.topic_id == topic.id,
        NewsItem.last_seen_at >= time_filter,
    ).order_by(
        NewsItem.hit_count.desc(),
        NewsItem.last_seen_at.desc(),
    ).limit(limit)

    result = await db.execute(query)
    return result.scalars().all()


@router.get("/{topic_slug}/news/{news_id}", response_model=NewsItemResponse)
async def get_news_item(topic_slug: str, news_id: int, db: AsyncSession = Depends(get_db)):
    """Get a news item by ID within a topic."""
    topic = await _resolve_topic(topic_slug, db)

    result = await db.execute(select(NewsItem).filter(NewsItem.id == news_id, NewsItem.topic_id == topic.id))
    news_item = result.scalars().first()

    if not news_item:
        raise HTTPException(status_code=404, detail="News item not found")

    return news_item


@router.get("/{topic_slug}/news/{news_id}/similar", response_model=List[NewsItemSimilarity])
async def get_similar_news(
    topic_slug: str,
    news_id: int,
    db: AsyncSession = Depends(get_db),
    limit: int = Query(5, ge=1, le=20),
):
    """Get similar news items within a topic."""
    topic = await _resolve_topic(topic_slug, db)

    result = await db.execute(select(NewsItem).filter(NewsItem.id == news_id, NewsItem.topic_id == topic.id))
    news_item = result.scalars().first()

    if not news_item:
        raise HTTPException(status_code=404, detail="News item not found")

    if news_item.embedding is None:
        return []

    try:
        faiss_service = get_faiss_service()
        query_vector = np.array(news_item.embedding, dtype=np.float32)
        similar_results = await faiss_service.search_similar(
            db, query_vector, k=limit + 1, min_similarity=0.5, topic_id=topic.id
        )

        similar_ids_scores = [(sid, score) for sid, score in similar_results if sid != news_id][:limit]
        if not similar_ids_scores:
            return []

        item_ids = [sid for sid, _ in similar_ids_scores]
        stmt = select(NewsItem).filter(NewsItem.id.in_(item_ids))
        result = await db.execute(stmt)
        db_items = {item.id: item for item in result.scalars().all()}

        news_items = []
        for item_id, similarity in similar_ids_scores:
            if item_id in db_items:
                db_item = db_items[item_id]
                item_data = {
                    "id": db_item.id,
                    "title": db_item.title,
                    "summary": db_item.summary,
                    "url": db_item.url,
                    "source_url": db_item.source_url,
                    "published_at": db_item.published_at,
                    "image_url": db_item.image_url,
                    "author": db_item.author,
                    "first_seen_at": db_item.first_seen_at,
                    "last_seen_at": db_item.last_seen_at,
                    "hit_count": db_item.hit_count,
                    "created_at": db_item.created_at,
                    "updated_at": db_item.updated_at,
                    "similarity": similarity,
                }
                news_items.append(NewsItemSimilarity.model_validate(item_data))

        return news_items

    except Exception as exc:
        logger.error(f"Error fetching similar items for news {news_id}: {exc}")
        return []


# ---- Topic-scoped Preference Vector Endpoints ----


@router.get("/{topic_slug}/preference-vectors", response_model=List[PreferenceVectorResponse])
async def get_preference_vectors(topic_slug: str, db: AsyncSession = Depends(get_db)):
    """Get all preference vectors for a topic."""
    if not settings.ENABLE_PREFERENCE_VECTORS:
        raise HTTPException(status_code=403, detail="Preference vector management is disabled")
    topic = await _resolve_topic(topic_slug, db)

    result = await db.execute(select(PreferenceVector).filter(PreferenceVector.topic_id == topic.id))
    return result.scalars().all()


@router.post("/{topic_slug}/preference-vectors", response_model=PreferenceVectorResponse)
async def create_preference_vector(
    topic_slug: str,
    vector_data: PreferenceVectorCreate,
    db: AsyncSession = Depends(get_db),
    embedding_service: EmbeddingService = Depends(get_embedding_service),
    _admin: dict = Depends(require_admin),
):
    """Create a new preference vector for a topic."""
    if not settings.ENABLE_PREFERENCE_VECTORS:
        raise HTTPException(status_code=403, detail="Preference vector management is disabled")
    topic = await _resolve_topic(topic_slug, db)

    try:
        embedding = await embedding_service.get_embedding(vector_data.description)
        if not embedding:
            raise HTTPException(status_code=422, detail="Failed to generate embedding")

        vector = PreferenceVector(
            title=vector_data.title,
            description=vector_data.description,
            embedding=embedding,
            topic_id=topic.id,
        )

        db.add(vector)
        await db.commit()
        await db.refresh(vector)

        clusters_data = await generate_clusters(
            db, settings.VISUALIZATION_TIME_RANGE, settings.VISUALIZATION_SIMILARITY, topic_id=topic.id, language=topic.language or "en"
        )
        await generate_umap_visualization(
            db,
            settings.VISUALIZATION_TIME_RANGE,
            settings.VISUALIZATION_SIMILARITY,
            topic_id=topic.id,
            language=topic.language or "en",
            clusters=clusters_data,
        )

        return vector

    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"Error creating preference vector: {exc}")
        raise HTTPException(status_code=422, detail=str(exc))


@router.put("/{topic_slug}/preference-vectors/{vector_id}", response_model=PreferenceVectorResponse)
async def update_preference_vector(
    topic_slug: str,
    vector_id: int,
    vector_data: PreferenceVectorCreate,
    db: AsyncSession = Depends(get_db),
    embedding_service: EmbeddingService = Depends(get_embedding_service),
    _admin: dict = Depends(require_admin),
):
    """Update a preference vector."""
    if not settings.ENABLE_PREFERENCE_VECTORS:
        raise HTTPException(status_code=403, detail="Preference vector management is disabled")
    topic = await _resolve_topic(topic_slug, db)

    try:
        result = await db.execute(
            select(PreferenceVector).filter(
                PreferenceVector.id == vector_id,
                PreferenceVector.topic_id == topic.id,
            )
        )
        vector = result.scalars().first()

        if not vector:
            raise HTTPException(status_code=404, detail="Preference vector not found")

        embedding = await embedding_service.get_embedding(vector_data.description)
        if not embedding:
            raise HTTPException(status_code=422, detail="Failed to generate embedding")

        vector.title = vector_data.title
        vector.description = vector_data.description
        vector.embedding = embedding

        await db.commit()
        await db.refresh(vector)

        clusters_data = await generate_clusters(
            db, settings.VISUALIZATION_TIME_RANGE, settings.VISUALIZATION_SIMILARITY, topic_id=topic.id, language=topic.language or "en"
        )
        await generate_umap_visualization(
            db,
            settings.VISUALIZATION_TIME_RANGE,
            settings.VISUALIZATION_SIMILARITY,
            topic_id=topic.id,
            language=topic.language or "en",
            clusters=clusters_data,
        )

        return vector

    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"Error updating preference vector: {exc}")
        raise HTTPException(status_code=422, detail=str(exc))


@router.delete("/{topic_slug}/preference-vectors/{vector_id}", response_model=bool)
async def delete_preference_vector(
    topic_slug: str,
    vector_id: int,
    db: AsyncSession = Depends(get_db),
    _admin: dict = Depends(require_admin),
):
    """Delete a preference vector."""
    if not settings.ENABLE_PREFERENCE_VECTORS:
        raise HTTPException(status_code=403, detail="Preference vector management is disabled")
    topic = await _resolve_topic(topic_slug, db)

    result = await db.execute(
        select(PreferenceVector).filter(
            PreferenceVector.id == vector_id,
            PreferenceVector.topic_id == topic.id,
        )
    )
    vector = result.scalars().first()

    if not vector:
        raise HTTPException(status_code=404, detail="Preference vector not found")

    await db.delete(vector)
    await db.commit()

    clusters_data = await generate_clusters(
        db, settings.VISUALIZATION_TIME_RANGE, settings.VISUALIZATION_SIMILARITY, topic_id=topic.id, language=topic.language or "en"
    )
    await generate_umap_visualization(
        db,
        settings.VISUALIZATION_TIME_RANGE,
        settings.VISUALIZATION_SIMILARITY,
        topic_id=topic.id,
        language=topic.language or "en",
        clusters=clusters_data,
    )

    return True
