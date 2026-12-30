"""Tests for Phase 1: Auth, PostgreSQL Sources, RSS-first Crawler, Embeddings, Agglomerative Clustering, Feed Sync."""
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import feedparser
import numpy as np
import pytest
from sqlalchemy import select

from app.models.news import NewsItem
from app.models.source import Source
from app.models.topic import Topic
from app.services.auth import create_access_token, verify_access_token, verify_admin_credentials
from app.services.crawler import Crawler, parse_rss_entry_metadata
from app.services.embedding import EmbeddingService
from app.services.faiss_service import cluster_normalized_vectors, normalize_vectors
from app.services.feed_sync import load_feed_packs, sync_feeds_from_directory


def test_admin_auth_tokens_and_tampering():
    assert verify_admin_credentials("admin@test.local", "supersecret")
    assert not verify_admin_credentials("admin@test.local", "wrong")

    token = create_access_token("admin@test.local", ttl_seconds=60)
    payload = verify_access_token(token)
    assert payload is not None
    assert payload["sub"] == "admin@test.local"
    assert payload["role"] == "admin"

    # Tampered signature rejected
    tampered = token[:-4] + "XXXX"
    assert verify_access_token(tampered) is None

    # Expired token rejected
    expired = create_access_token("admin@test.local", ttl_seconds=-5)
    assert verify_access_token(expired) is None


def test_parse_rss_entry_metadata_extracts_clean_fields():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
      <channel>
        <title>Test Feed</title>
        <item>
          <title>  Grid Batteries Reach Record Output  </title>
          <link>https://example.org/grid-batteries</link>
          <description>&lt;p&gt;Utility-scale &lt;b&gt;storage&lt;/b&gt; grew 40% year over year.&lt;/p&gt;</description>
          <author>Jane Reporter</author>
          <pubDate>Tue, 29 Dec 2026 10:30:00 GMT</pubDate>
          <media:content url="https://example.org/img.jpg" type="image/jpeg" />
        </item>
      </channel>
    </rss>"""
    parsed = feedparser.parse(xml)
    meta = parse_rss_entry_metadata(parsed.entries[0])

    assert meta["title"] == "Grid Batteries Reach Record Output"
    assert meta["url"] == "https://example.org/grid-batteries"
    assert meta["summary"] == "Utility-scale storage grew 40% year over year."
    assert meta["author"] == "Jane Reporter"
    assert meta["image_url"] == "https://example.org/img.jpg"
    assert meta["published_at"] == datetime(2026, 12, 29, 10, 30, 0, tzinfo=timezone.utc)


def test_agglomerative_clustering_prevents_single_linkage_snowball():
    """Verify agglomerative average-linkage does not merge two distinct stories linked only by a bridge."""
    # Story A around [1, 0, 0, ...], Story B around [0, 1, 0, ...], plus a midpoint bridge
    vecs = np.array(
        [
            [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],  # A1
            [0.98, 0.15, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],  # A2
            [0.70, 0.71, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],  # Bridge (sim ~0.70 to both A and B)
            [0.15, 0.98, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],  # B1
            [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],  # B2
        ],
        dtype=np.float32,
    )
    vecs = normalize_vectors(vecs)
    ids = [1, 2, 3, 4, 5]

    # Single-linkage transitive closure merges everything into 1 giant cluster at threshold 0.65
    transitive = cluster_normalized_vectors(vecs, ids, min_similarity=0.65, algorithm="transitive")
    assert len(transitive) == 1
    assert len(next(iter(transitive.values()))) == 5

    # Agglomerative average linkage keeps Story A and Story B cleanly separated!
    agglom = cluster_normalized_vectors(vecs, ids, min_similarity=0.65, algorithm="agglomerative", linkage="average")
    assert len(agglom) == 2
    cluster_id_sets = [set(item["id"] for item in members) for members in agglom.values()]
    assert any({1, 2}.issubset(s) for s in cluster_id_sets)
    assert any({4, 5}.issubset(s) for s in cluster_id_sets)
    assert not any({1, 5}.issubset(s) for s in cluster_id_sets)


@pytest.mark.asyncio
async def test_embedding_service_openai_compatible_batching(monkeypatch):
    service = EmbeddingService(
        provider="openai_compatible",
        model="bge-m3",
        api_base="http://ollama.local:11434/v1",
        api_key="",
        batch_size=2,
    )
    assert service.is_configured() is True

    calls = []

    async def fake_post(self, url, headers=None, json=None):
        calls.append((url, json["input"]))
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json.return_value = {
            "data": [
                {"index": i, "embedding": [float(i + 1)] * 8}
                for i in range(len(json["input"]))
            ]
        }
        return resp

    import httpx
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    result = await service.get_embeddings(["first", "second", "third"])
    assert len(calls) == 2  # batch_size=2 -> 2 requests for 3 texts
    assert calls[0][0] == "http://ollama.local:11434/v1/embeddings"
    assert len(result) == 3
    assert result[0] == [1.0] * 8
    assert result[2] == [1.0] * 8


@pytest.mark.asyncio
async def test_crawler_rss_first_conditional_get_and_no_scraping(db_session):
    topic = Topic(name="Energy", slug="energy", language="de")
    db_session.add(topic)
    await db_session.flush()

    source = Source(
        topic_id=topic.id,
        url="https://feed.example.de/rss.xml",
        type="rss",
        name="Example Energy",
        enabled=True,
        scrape_full_text=False,
    )
    db_session.add(source)
    await db_session.commit()

    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Energy</title>
      <item>
        <title>Offshore Wind Auction Concludes</title>
        <link>https://news.example.de/wind-1</link>
        <description>Bidders secured 2 GW in the North Sea.</description>
        <pubDate>Tue, 29 Dec 2026 08:00:00 GMT</pubDate>
      </item>
    </channel></rss>"""

    fake_embedder = MagicMock(spec=EmbeddingService)
    fake_embedder.get_embeddings = AsyncMock(return_value=[[0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8]])

    crawler = Crawler(embedding_service=fake_embedder)
    crawler._fetch_content = AsyncMock(side_effect=AssertionError("Should NOT scrape article page in RSS-first mode"))

    # First crawl: 200 OK with ETag
    resp_200 = MagicMock()
    resp_200.status_code = 200
    resp_200.text = rss_xml
    resp_200.headers = {"etag": '"v1-etag"', "last-modified": "Tue, 29 Dec 2026 09:00:00 GMT"}
    resp_200.raise_for_status = MagicMock()

    crawler.http_client.get = AsyncMock(return_value=resp_200)
    await crawler.crawl_source(source, session=db_session)

    items = (await db_session.execute(select(NewsItem).where(NewsItem.topic_id == topic.id))).scalars().all()
    assert len(items) == 1
    assert items[0].title == "Offshore Wind Auction Concludes"
    assert items[0].summary == "Bidders secured 2 GW in the North Sea."
    assert source.etag == '"v1-etag"'
    assert source.last_crawled_at is not None
    assert source.last_error is None

    # Second crawl: verify conditional GET headers sent and 304 Not Modified handled cleanly
    resp_304 = MagicMock()
    resp_304.status_code = 304
    crawler.http_client.get = AsyncMock(return_value=resp_304)

    await crawler.crawl_source(source, session=db_session)
    _, kwargs = crawler.http_client.get.call_args
    assert kwargs["headers"]["If-None-Match"] == '"v1-etag"'
    assert kwargs["headers"]["If-Modified-Since"] == "Tue, 29 Dec 2026 09:00:00 GMT"
    await crawler.close()


@pytest.mark.asyncio
async def test_declarative_feed_pack_sync(db_session, tmp_path: Path):
    pack_yaml = tmp_path / "science.yaml"
    pack_yaml.write_text(
        """
slug: science
name: Science
language: en
description: Peer-reviewed discoveries and space news
feeds:
  - name: Nature News
    url: https://www.nature.com/nature.rss
  - name: ScienceDaily
    url: https://www.sciencedaily.com/rss/all.xml
""",
        encoding="utf-8",
    )

    loaded = load_feed_packs(str(tmp_path))
    assert len(loaded) == 1
    assert loaded[0]["slug"] == "science"
    assert len(loaded[0]["feeds"]) == 2

    stats1 = await sync_feeds_from_directory(db_session, feeds_dir=str(tmp_path))
    assert stats1["topics_created"] == 1
    assert stats1["sources_created"] == 2

    # Idempotent re-sync creates 0 duplicates
    stats2 = await sync_feeds_from_directory(db_session, feeds_dir=str(tmp_path))
    assert stats2["topics_created"] == 0
    assert stats2["sources_created"] == 0

    # Verify starter repo feeds/ directory parses cleanly
    repo_feeds = load_feed_packs(str(Path(__file__).resolve().parent.parent / "feeds"))
    assert {t["slug"] for t in repo_feeds} >= {"world", "tech"}
