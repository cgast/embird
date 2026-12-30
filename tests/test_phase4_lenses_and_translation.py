"""Tests for Phase 4: Preference Vector Lenses on briefings and cached cross-language story translation."""
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.models.edition import Edition, Story
from app.models.preference_vector import PreferenceVector
from app.models.topic import Topic
from app.routes import api as api_module
from app.services.db import get_db
from app.services.edition_service import (
    compute_story_lens_scores,
    get_or_create_story_translations,
)
from app.services.synthesizer import StorySynthesizer


@pytest.mark.asyncio
async def test_lens_scoring_and_reranking_api(db_session):
    now = datetime.now(timezone.utc)
    topic = Topic(name="Energy", slug="energy", language="en")
    db_session.add(topic)
    await db_session.flush()

    edition = Edition(
        topic_id=topic.id,
        edition_date=now.date(),
        slot="daily",
        window_hours=24,
        status="published",
        article_count=6,
        source_count=3,
        story_count=2,
        published_at=now,
    )
    db_session.add(edition)
    await db_session.flush()

    story_oil = Story(
        edition_id=edition.id,
        topic_id=topic.id,
        rank=1,
        cluster_key="oil-1",
        headline="Oil Prices Steady Ahead of OPEC Meeting",
        short_summary="Crude benchmarks traded flat.",
        talking_points=["Supply quotas unchanged"],
        perspectives=[],
        timeline=[],
        citations=[],
        source_count=3,
        article_count=3,
        score=90.0,
        centroid_embedding=[1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    )
    story_grid = Story(
        edition_id=edition.id,
        topic_id=topic.id,
        rank=2,
        cluster_key="grid-2",
        headline="Grid Battery Storage Capacity Doubles",
        short_summary="Utility-scale batteries expanded across Europe.",
        talking_points=["Grid congestion eased"],
        perspectives=[],
        timeline=[],
        citations=[],
        source_count=2,
        article_count=3,
        score=60.0,
        centroid_embedding=[0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    )
    db_session.add_all([story_oil, story_grid])

    lens_grid = PreferenceVector(
        topic_id=topic.id,
        title="Grid & Storage",
        description="Grid-scale batteries, transmission, and renewable integration",
        embedding=[0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    )
    db_session.add(lens_grid)
    await db_session.commit()

    # Unit check on compute_story_lens_scores
    matrix = compute_story_lens_scores([story_oil, story_grid], [lens_grid])
    assert matrix[story_grid.id][lens_grid.id] == pytest.approx(1.0, abs=1e-3)
    assert matrix[story_oil.id][lens_grid.id] == pytest.approx(0.0, abs=1e-3)

    # API check: editorial order has Oil #1, Lens order promotes Grid #1
    app = FastAPI()
    app.include_router(api_module.router, prefix="/api")

    async def _override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        default_res = await client.get("/api/energy/editions/latest")
        assert default_res.status_code == 200
        assert default_res.json()["stories"][0]["cluster_key"] == "oil-1"

        lens_res = await client.get(f"/api/energy/editions/latest?lens_id={lens_grid.id}")
        assert lens_res.status_code == 200
        data = lens_res.json()
        assert data["active_lens_id"] == lens_grid.id
        assert data["active_lens_title"] == "Grid & Storage"
        assert data["stories"][0]["cluster_key"] == "grid-2"
        assert data["stories"][0]["lens_score"] == pytest.approx(1.0, abs=1e-2)

        missing_lens = await client.get("/api/energy/editions/latest?lens_id=99999")
        assert missing_lens.status_code == 404


@pytest.mark.asyncio
async def test_cached_story_translation_and_api(db_session, monkeypatch):
    now = datetime.now(timezone.utc)
    topic = Topic(name="World", slug="world", language="en")
    db_session.add(topic)
    await db_session.flush()

    edition = Edition(
        topic_id=topic.id,
        edition_date=now.date(),
        slot="daily",
        window_hours=24,
        status="published",
        article_count=4,
        source_count=2,
        story_count=1,
        published_at=now,
    )
    db_session.add(edition)
    await db_session.flush()

    story = Story(
        edition_id=edition.id,
        topic_id=topic.id,
        rank=1,
        cluster_key="treaty-1",
        headline="Nations Sign Clean Shipping Accord",
        short_summary="Maritime ministers agreed on zero-emission corridors.",
        category_tag="Climate",
        talking_points=["Starts in 2028"],
        perspectives=[{"source": "Ports", "viewpoint": "Seek green fuel funding"}],
        background="Shipping accounts for 3% of emissions.",
        quote=None,
        timeline=[],
        citations=[],
        source_count=2,
        article_count=4,
        score=80.0,
        centroid_embedding=[0.5] * 8,
    )
    db_session.add(story)
    await db_session.commit()

    # Translate once with a mocked synthesizer
    mock_synth = StorySynthesizer(enabled=True, api_key="sk-test", model="gpt-4o-mini")
    mock_synth.translate_story = AsyncMock(
        return_value={
            "headline": "Staaten unterzeichnen Abkommen für saubere Schifffahrt",
            "short_summary": "Verkehrsminister vereinbarten emissionsfreie Korridore.",
            "category_tag": "Klima",
            "talking_points": ["Startet 2028"],
            "perspectives": [{"source": "Häfen", "viewpoint": "Fordern Förderung für grüne Kraftstoffe"}],
            "background": "Schifffahrt macht 3% der Emissionen aus.",
            "quote": None,
            "synthesized": True,
        }
    )

    tr_map_1 = await get_or_create_story_translations(
        db=db_session,
        stories=[story],
        target_language="de",
        source_language="en",
        synthesizer=mock_synth,
    )
    assert story.id in tr_map_1
    assert tr_map_1[story.id].headline == "Staaten unterzeichnen Abkommen für saubere Schifffahrt"
    assert mock_synth.translate_story.await_count == 1

    # Second call hits DB cache with zero additional LLM calls
    tr_map_2 = await get_or_create_story_translations(
        db=db_session,
        stories=[story],
        target_language="de",
        source_language="en",
        synthesizer=mock_synth,
    )
    assert tr_map_2[story.id].headline == "Staaten unterzeichnen Abkommen für saubere Schifffahrt"
    assert mock_synth.translate_story.await_count == 1

    # API serves cached translation cleanly on both edition and single-story routes
    app = FastAPI()
    app.include_router(api_module.router, prefix="/api")

    async def _override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        ed_res = await client.get("/api/world/editions/latest?lang=de")
        assert ed_res.status_code == 200
        ed_body = ed_res.json()
        assert ed_body["translated_to"] == "de"
        assert ed_body["stories"][0]["headline"] == "Staaten unterzeichnen Abkommen für saubere Schifffahrt"
        assert ed_body["stories"][0]["translated_to"] == "de"

        story_res = await client.get(f"/api/world/stories/{story.id}?lang=de")
        assert story_res.status_code == 200
        assert story_res.json()["headline"] == "Staaten unterzeichnen Abkommen für saubere Schifffahrt"

        bad_lang = await client.get("/api/world/editions/latest?lang=xx")
        assert bad_lang.status_code == 400
