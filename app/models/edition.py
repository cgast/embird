"""SQLAlchemy models and Pydantic schemas for scheduled Editions and synthesized Stories."""
from datetime import date, datetime
from typing import Dict, List, Optional
from pydantic import BaseModel, Field
from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    func,
)
from pgvector.sqlalchemy import Vector

from app.config import settings
from app.models.news import Base


class Edition(Base):
    """Immutable scheduled news edition (e.g., daily/morning/evening briefing) for a topic."""

    __tablename__ = "editions"

    id = Column(Integer, primary_key=True, index=True)
    topic_id = Column(
        Integer,
        ForeignKey("topics.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    edition_date = Column(Date, nullable=False, index=True)
    slot = Column(String(32), nullable=False, default="daily")  # e.g. 'daily', 'morning', 'evening', '06:00'
    window_hours = Column(Integer, nullable=False, default=24)
    status = Column(String(32), nullable=False, default="published")  # pending | generating | published | failed
    article_count = Column(Integer, nullable=False, default=0)
    source_count = Column(Integer, nullable=False, default=0)
    story_count = Column(Integer, nullable=False, default=0)
    model_name = Column(String(128), nullable=True)
    error_message = Column(Text, nullable=True)
    published_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        UniqueConstraint("topic_id", "edition_date", "slot", name="uix_editions_topic_date_slot"),
        Index("idx_editions_topic_date", "topic_id", "edition_date"),
    )

    def __repr__(self) -> str:
        return (
            f"<Edition(id={self.id}, topic_id={self.topic_id}, "
            f"date={self.edition_date}, slot={self.slot}, status={self.status})>"
        )


class Story(Base):
    """Synthesized multi-source story card belonging to an Edition."""

    __tablename__ = "stories"

    id = Column(Integer, primary_key=True, index=True)
    edition_id = Column(
        Integer,
        ForeignKey("editions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    topic_id = Column(
        Integer,
        ForeignKey("topics.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    rank = Column(Integer, nullable=False)
    cluster_key = Column(String(128), nullable=True)
    headline = Column(Text, nullable=False)
    short_summary = Column(Text, nullable=False)
    category_tag = Column(String(128), nullable=True)
    talking_points = Column(JSON, nullable=False, default=list)
    perspectives = Column(JSON, nullable=False, default=list)
    background = Column(Text, nullable=True)
    quote = Column(JSON, nullable=True)
    timeline = Column(JSON, nullable=False, default=list)
    citations = Column(JSON, nullable=False, default=list)
    image_url = Column(Text, nullable=True)
    source_count = Column(Integer, nullable=False, default=0)
    article_count = Column(Integer, nullable=False, default=0)
    score = Column(Float, nullable=False, default=0.0)
    is_developing = Column(Boolean, nullable=False, default=False, server_default="false")
    synthesized = Column(Boolean, nullable=False, default=False, server_default="false")
    centroid_embedding = Column(Vector(settings.VECTOR_DIMENSIONS), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        Index("idx_stories_edition_rank", "edition_id", "rank"),
        Index("idx_stories_topic_created", "topic_id", "created_at"),
    )

    def __repr__(self) -> str:
        return f"<Story(id={self.id}, edition_id={self.edition_id}, rank={self.rank}, headline={self.headline[:40]!r})>"


class StoryTranslation(Base):
    """Cached LLM translation of a synthesized Story into a target language."""

    __tablename__ = "story_translations"

    id = Column(Integer, primary_key=True, index=True)
    story_id = Column(
        Integer,
        ForeignKey("stories.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    language = Column(String(16), nullable=False)
    headline = Column(Text, nullable=False)
    short_summary = Column(Text, nullable=False)
    category_tag = Column(String(128), nullable=True)
    talking_points = Column(JSON, nullable=False, default=list)
    perspectives = Column(JSON, nullable=False, default=list)
    background = Column(Text, nullable=True)
    quote = Column(JSON, nullable=True)
    model_name = Column(String(128), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("story_id", "language", name="uix_story_translations_story_lang"),
    )

    def __repr__(self) -> str:
        return f"<StoryTranslation(story_id={self.story_id}, language={self.language})>"


# ---- Pydantic schemas ----


class StoryPerspective(BaseModel):
    source: str
    viewpoint: str


class StoryQuote(BaseModel):
    text: str
    attribution: Optional[str] = None


class StoryTimelineEntry(BaseModel):
    date: str
    headline: str
    summary: Optional[str] = None
    edition_id: Optional[int] = None
    story_id: Optional[int] = None


class StoryCitation(BaseModel):
    news_id: Optional[int] = None
    title: str
    url: str
    source_url: Optional[str] = None
    publisher: str
    domain: str
    published_at: Optional[str] = None
    image_url: Optional[str] = None


class StoryResponse(BaseModel):
    id: int
    edition_id: int
    topic_id: int
    rank: int
    cluster_key: Optional[str] = None
    headline: str
    short_summary: str
    category_tag: Optional[str] = None
    talking_points: List[str] = Field(default_factory=list)
    perspectives: List[StoryPerspective] = Field(default_factory=list)
    background: Optional[str] = None
    quote: Optional[StoryQuote] = None
    timeline: List[StoryTimelineEntry] = Field(default_factory=list)
    citations: List[StoryCitation] = Field(default_factory=list)
    image_url: Optional[str] = None
    source_count: int = 0
    article_count: int = 0
    score: float = 0.0
    is_developing: bool = False
    synthesized: bool = False
    lens_score: Optional[float] = None
    lens_matches: Dict[str, float] = Field(default_factory=dict)
    translated_to: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True


class EditionSummaryResponse(BaseModel):
    id: int
    topic_id: int
    edition_date: date
    slot: str
    window_hours: int
    status: str
    article_count: int
    source_count: int
    story_count: int
    model_name: Optional[str] = None
    published_at: Optional[datetime] = None
    created_at: datetime

    class Config:
        from_attributes = True


class EditionDetailResponse(EditionSummaryResponse):
    topic_slug: Optional[str] = None
    topic_name: Optional[str] = None
    language: Optional[str] = None
    active_lens_id: Optional[int] = None
    active_lens_title: Optional[str] = None
    translated_to: Optional[str] = None
    stories: List[StoryResponse] = Field(default_factory=list)


class EditionGenerateRequest(BaseModel):
    edition_date: Optional[date] = None
    slot: str = "daily"
    window_hours: Optional[int] = None
    force: bool = True
