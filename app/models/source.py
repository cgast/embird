"""PostgreSQL model and Pydantic schemas for news sources (RSS feeds and homepages)."""
from datetime import datetime
from typing import Optional
from pydantic import BaseModel, validator
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)

from app.models.news import Base


class Source(Base):
    """SQLAlchemy model for news sources stored in PostgreSQL."""

    __tablename__ = "sources"

    id = Column(Integer, primary_key=True, index=True)
    topic_id = Column(
        Integer,
        ForeignKey("topics.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    url = Column(Text, nullable=False)
    type = Column(String(32), nullable=False, default="rss")  # 'rss' or 'homepage'
    name = Column(Text, nullable=True)  # Optional human-readable publisher name
    language = Column(String(16), nullable=True)
    enabled = Column(Boolean, nullable=False, default=True, server_default="true")
    scrape_full_text = Column(Boolean, nullable=False, default=False, server_default="false")
    etag = Column(Text, nullable=True)
    last_modified = Column(Text, nullable=True)
    last_crawled_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        UniqueConstraint("topic_id", "url", name="uix_sources_topic_url"),
    )

    def __repr__(self) -> str:
        return f"<Source(id={self.id}, topic_id={self.topic_id}, type={self.type}, url={self.url})>"


class SourceBase(BaseModel):
    """Base schema for a news source."""

    url: str
    type: str = "rss"
    name: Optional[str] = None
    language: Optional[str] = None
    enabled: bool = True
    scrape_full_text: bool = False

    @validator("type")
    def validate_type(cls, v: str) -> str:
        if v not in ("rss", "homepage"):
            raise ValueError('Type must be either "rss" or "homepage"')
        return v

    @validator("url")
    def validate_url(cls, v: str) -> str:
        v = v.strip()
        if not v.startswith(("http://", "https://")):
            raise ValueError("URL must start with http:// or https://")
        return v


class SourceCreate(SourceBase):
    """Schema for creating a new source."""


class SourceUpdate(BaseModel):
    """Schema for updating source metadata or crawl flags."""

    name: Optional[str] = None
    type: Optional[str] = None
    language: Optional[str] = None
    enabled: Optional[bool] = None
    scrape_full_text: Optional[bool] = None

    @validator("type")
    def validate_type(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in ("rss", "homepage"):
            raise ValueError('Type must be either "rss" or "homepage"')
        return v


class SourceResponse(SourceBase):
    """Schema for returning a source (backward-compatible with legacy URL response)."""

    id: int
    topic_id: int = 1
    created_at: datetime
    updated_at: datetime
    last_crawled_at: Optional[datetime] = None
    last_error: Optional[str] = None

    class Config:
        from_attributes = True


# Backward-compatible aliases
URLCreate = SourceCreate
URLResponse = SourceResponse
