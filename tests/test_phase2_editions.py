"""Tests for Phase 2: LLM StorySynthesizer, EditionService, developing timelines, RSS export, and API routes."""
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models.edition import Edition, Story
from app.models.news import NewsItem
from app.models.source import Source
from app.models.topic import Topic
from app.routes import api as api_module
from app.services.db import get_db
from app.services.edition_service import (
    generate_edition,
    get_due_slot,
    publish_due_editions,
    render_edition_rss,
    score_story_cluster,
)
from app.services.synthesizer import (
    StorySynthesizer,
    extract_json_object,
    normalize_synthesis_payload,
)


def test_extract_json_object_and_normalization():
    fenced = 'Sure! Here is the JSON:\n```json\n{"headline": "EU Approves Grid Reform", "short_summary": "Lawmakers passed new grid rules.", "talking_points": ["- Faster permitting", "• Cross-border links"], "perspectives": [{"source": "Utilities", "viewpoint": "Welcome certainty"}], "background": "Grid bottlenecks grew since 2022.", "quote": {"text": "This unlocks renewables", "attribution": "Energy Minister"}}\n```'
    parsed = extract_json_object(fenced)
    assert parsed is not None

    norm = normalize_synthesis_payload(parsed, {"headline": "Fallback", "short_summary": "Fallback"})
    assert norm["headline"] == "EU Approves Grid Reform"
    assert norm["talking_points"] == ["Faster permitting", "Cross-border links"]
    assert norm["perspectives"] == [{"source": "Utilities", "viewpoint": "Welcome certainty"}]
    assert norm["quote"] == {"text": "This unlocks renewables", "attribution": "Energy Minister"}
    assert norm["synthesized"] is True


def test_get_due_slot_schedule():
    # Default schedule is 6,18 UTC
    d1, s1 = get_due_slot(datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc))
    assert d1 == date(2026, 12, 30) and s1 == "06:00"

    d2, s2 = get_due_slot(datetime(2026, 12, 30, 20, 0, tzinfo=timezone.utc))
    assert d2 == date(2026, 12, 30) and s2 == "18:00"

    d3, s3 = get_due_slot(datetime(2026, 12, 30, 3, 0, tzinfo=timezone.utc))
    assert d3 == date(2026, 12, 29) and s3 == "18:00"


@pytest.mark.asyncio
async def test_synthesizer_llm_and_fallback():
    articles = [
        {
            "title": "Central Bank Holds Rates Steady",
            "summary": "Policymakers kept benchmark rates unchanged amid cooling inflation.",
            "publisher": "Reuters",
            "domain": "reuters.com",
            "similarity": 0.96,
        },
        {
            "title": "Markets Rally After Rate Pause",
            "summary": "Equities climbed as investors welcomed the pause.",
            "publisher": "Bloomberg",
            "domain": "bloomberg.com",
            "similarity": 0.91,
        },
    ]

    # Disabled synthesizer returns deterministic fallback
    disabled_synth = StorySynthesizer(enabled=False)
    fallback = await disabled_synth.synthesize_story(articles, topic_name="Economy", language="en")
    assert fallback["synthesized"] is False
    assert fallback["headline"] == "Central Bank Holds Rates Steady"
    assert len(fallback["talking_points"]) == 1

    # Configured synthesizer calling mocked LLM endpoint
    active_synth = StorySynthesizer(
        enabled=True,
        api_key="sk-test",
        base_url="https://api.openai.com/v1",
        model="gpt-4o-mini",
    )
    active_synth._call_chat_completion = AsyncMock(
        return_value='{"headline": "Central Bank Pauses Rate Moves as Inflation Cools", "short_summary": "Policymakers held rates steady while equity markets rose.", "category_tag": "Monetary Policy", "talking_points": ["Rates kept unchanged", "Inflation showing signs of cooling"], "perspectives": [{"source": "Investors", "viewpoint": "Welcomed the pause with a broad rally"}], "background": null, "quote": null}'
    )
    result = await active_synth.synthesize_story(articles, topic_name="Economy", language="en")
    assert result["synthesized"] is True
    assert result["headline"] == "Central Bank Pauses Rate Moves as Inflation Cools"
    assert result["category_tag"] == "Monetary Policy"
    assert len(result["perspectives"]) == 1


@pytest.mark.asyncio
async def test_edition_generation_and_developing_story_timeline(db_session):
    now = datetime.now(timezone.utc)
    topic = Topic(name="Technology", slug="tech", description="Tech news", language="en")
    db_session.add(topic)
    await db_session.flush()

    db_session.add_all(
        [
            Source(topic_id=topic.id, url="https://arstechnica.com/feed", type="rss", name="Ars Technica"),
            Source(topic_id=topic.id, url="https://theverge.com/rss", type="rss", name="The Verge"),
            Source(topic_id=topic.id, url="https://wired.com/rss", type="rss", name="Wired"),
        ]
    )

    # Seed an earlier published edition from yesterday with a matching story centroid
    yesterday = now.date() - timedelta(days=1)
    prior_edition = Edition(
        topic_id=topic.id,
        edition_date=yesterday,
        slot="daily",
        window_hours=24,
        status="published",
        article_count=3,
        source_count=2,
        story_count=1,
        published_at=now - timedelta(days=1),
    )
    db_session.add(prior_edition)
    await db_session.flush()

    story_a_vec = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    story_b_vec = [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]

    db_session.add(
        Story(
            edition_id=prior_edition.id,
            topic_id=topic.id,
            rank=1,
            cluster_key="prior-a",
            headline="OpenAI Teases Next-Gen Reasoning Chip",
            short_summary="Initial rumors pointed to custom silicon.",
            talking_points=["Early leaks surfaced"],
            perspectives=[],
            timeline=[],
            citations=[],
            source_count=2,
            article_count=2,
            score=50.0,
            centroid_embedding=story_a_vec,
        )
    )

    # Seed today's multi-source articles for Story A (3 publishers) and Story B (2 publishers)
    articles = [
        NewsItem(
            topic_id=topic.id,
            title="Custom AI Silicon Unveiled by OpenAI",
            summary="OpenAI formally announced its inference chip.",
            url="https://arstechnica.com/chip-1",
            source_url="https://arstechnica.com/feed",
            image_url="https://arstechnica.com/chip.png",
            published_at=now - timedelta(hours=2),
            first_seen_at=now - timedelta(hours=2),
            last_seen_at=now - timedelta(hours=1),
            hit_count=2,
            embedding=[0.99, 0.05, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        ),
        NewsItem(
            topic_id=topic.id,
            title="OpenAI Announces First In-House AI Chip",
            summary="The chip targets lower inference latency and power draw.",
            url="https://theverge.com/chip-2",
            source_url="https://theverge.com/rss",
            published_at=now - timedelta(hours=3),
            first_seen_at=now - timedelta(hours=3),
            last_seen_at=now - timedelta(hours=1),
            hit_count=1,
            embedding=[0.98, 0.08, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        ),
        NewsItem(
            topic_id=topic.id,
            title="Inside OpenAI's New Custom Accelerator",
            summary="Analysts say the chip challenges Nvidia's inference dominance.",
            url="https://wired.com/chip-3",
            source_url="https://wired.com/rss",
            published_at=now - timedelta(hours=1),
            first_seen_at=now - timedelta(hours=1),
            last_seen_at=now - timedelta(hours=1),
            hit_count=1,
            embedding=[0.97, 0.06, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        ),
        NewsItem(
            topic_id=topic.id,
            title="Linux 7.0 Kernel Releases With Rust Drivers",
            summary="Major milestone for Rust support in the kernel.",
            url="https://arstechnica.com/linux-7",
            source_url="https://arstechnica.com/feed",
            published_at=now - timedelta(hours=4),
            first_seen_at=now - timedelta(hours=4),
            last_seen_at=now - timedelta(hours=2),
            hit_count=1,
            embedding=[0.0, 0.99, 0.05, 0.0, 0.0, 0.0, 0.0, 0.0],
        ),
        NewsItem(
            topic_id=topic.id,
            title="Linux 7.0 Lands With Expanded Rust Subsystem",
            summary="Linus Torvalds tagged the new release Sunday.",
            url="https://wired.com/linux-7",
            source_url="https://wired.com/rss",
            published_at=now - timedelta(hours=5),
            first_seen_at=now - timedelta(hours=5),
            last_seen_at=now - timedelta(hours=2),
            hit_count=1,
            embedding=[0.02, 0.98, 0.04, 0.0, 0.0, 0.0, 0.0, 0.0],
        ),
    ]
    db_session.add_all(articles)
    await db_session.commit()

    mock_synth = StorySynthesizer(enabled=True, api_key="sk-test", model="gpt-4o-mini")
    mock_synth._call_chat_completion = AsyncMock(
        side_effect=[
            '{"headline": "OpenAI Unveils Custom Inference Silicon", "short_summary": "Three outlets report OpenAI launched an in-house inference chip.", "category_tag": "Semiconductors", "talking_points": ["Targets lower latency", "Challenges Nvidia"], "perspectives": [{"source": "Wired / Analysts", "viewpoint": "Could pressure Nvidia margins"}], "background": "Follows prior leaks.", "quote": null}',
            '{"headline": "Linux 7.0 Releases With Broader Rust Driver Support", "short_summary": "Linux 7.0 introduces expanded Rust subsystem drivers.", "category_tag": "Open Source", "talking_points": ["Rust driver milestone"], "perspectives": [], "background": null, "quote": null}',
        ]
    )

    edition = await generate_edition(
        db=db_session,
        topic=topic,
        edition_date=now.date(),
        slot="daily",
        window_hours=24,
        force=True,
        synthesizer=mock_synth,
    )

    assert edition.status == "published"
    assert edition.story_count == 2
    assert edition.article_count == 5
    assert edition.source_count == 3

    stories = (
        await db_session.execute(select(Story).where(Story.edition_id == edition.id).order_by(Story.rank.asc()))
    ).scalars().all()
    assert len(stories) == 2

    # Story A had 3 unique sources so it ranks #1 and links to yesterday's story as developing!
    top_story = stories[0]
    assert top_story.rank == 1
    assert top_story.source_count == 3
    assert top_story.is_developing is True
    assert len(top_story.timeline) == 1
    assert top_story.timeline[0]["date"] == yesterday.isoformat()
    assert top_story.image_url == "https://arstechnica.com/chip.png"
    assert {c["publisher"] for c in top_story.citations} == {"Ars Technica", "The Verge", "Wired"}

    # Verify RSS 2.0 XML export parses cleanly and contains both stories
    rss_xml = render_edition_rss(topic, edition, stories, base_url="https://news.example.org")
    root = ET.fromstring(rss_xml)
    assert root.tag == "rss"
    channel = root.find("channel")
    items = channel.findall("item")
    assert len(items) == 2
    assert items[0].find("title").text == "OpenAI Unveils Custom Inference Silicon"


@pytest.mark.asyncio
async def test_api_auth_sources_and_edition_endpoints(db_session):
    """End-to-end FastAPI ASGI check of auth enforcement, sources CRUD, and edition/RSS routes."""
    import httpx

    app = FastAPI()
    app.include_router(api_module.router, prefix="/api")

    async def _override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Unauthenticated write is rejected with 401
        res = await client.post("/api/topics", json={"name": "World", "slug": "world", "language": "de"})
        assert res.status_code == 401

        # 2. Login returns a signed token and /auth/me validates it
        login_res = await client.post("/api/auth/login", json={"username": "admin@test.local", "password": "supersecret"})
        assert login_res.status_code == 200
        token = login_res.json()["token"]
        headers = {"Authorization": f"Bearer {token}"}

        me_res = await client.get("/api/auth/me", headers=headers)
        assert me_res.status_code == 200
        assert me_res.json()["authenticated"] is True

        # 3. Create topic persists language properly (bugfix!)
        create_res = await client.post(
            "/api/topics",
            json={"name": "Energie", "slug": "energie", "description": "Strom & Netz", "language": "de"},
            headers=headers,
        )
        assert create_res.status_code == 200
        assert create_res.json()["language"] == "de"

        # 4. PostgreSQL Source CRUD via /{topic_slug}/urls
        src_res = await client.post(
            "/api/energie/urls",
            json={"url": "https://example.de/rss", "type": "rss", "name": "Example DE"},
            headers=headers,
        )
        assert src_res.status_code == 200
        src_id = src_res.json()["id"]
        assert src_res.json()["name"] == "Example DE"

        upd_res = await client.put(
            f"/api/energie/urls/{src_id}",
            json={"scrape_full_text": True, "enabled": True},
            headers=headers,
        )
        assert upd_res.status_code == 200
        assert upd_res.json()["scrape_full_text"] is True

        list_res = await client.get("/api/energie/urls")
        assert list_res.status_code == 200
        assert len(list_res.json()) == 1

        # 5. Generate edition via API (using static API key auth as well)
        gen_res = await client.post(
            "/api/energie/editions/generate",
            json={"slot": "daily", "force": True},
            headers={"X-API-Key": "test-static-api-key"},
        )
        assert gen_res.status_code == 200
        ed_data = gen_res.json()
        assert ed_data["topic_slug"] == "energie"
        assert ed_data["status"] == "published"

        # 6. Public read endpoints: /editions, /editions/latest, /editions/{date}, /edition.json, /feed.xml
        assert len((await client.get("/api/energie/editions")).json()) == 1
        assert (await client.get("/api/energie/editions/latest")).status_code == 200
        assert (await client.get(f"/api/energie/editions/{ed_data['edition_date']}")).status_code == 200
        assert (await client.get("/api/energie/edition.json")).status_code == 200

        feed_res = await client.get("/api/energie/feed.xml")
        assert feed_res.status_code == 200
        assert "application/rss+xml" in feed_res.headers["content-type"]
        ET.fromstring(feed_res.text)
