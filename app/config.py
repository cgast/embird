import os
from typing import List
from pydantic_settings import BaseSettings
from pathlib import Path


def _env_bool(name: str, default: str = "False") -> bool:
    return os.environ.get(name, default).lower() in ("true", "1", "t", "yes")


class Settings(BaseSettings):
    # App Settings
    APP_NAME: str = "EmBird"
    DEBUG: bool = _env_bool("DEBUG", "False")
    ENABLE_URL_MANAGEMENT: bool = _env_bool("ENABLE_URL_MANAGEMENT", "True")
    ENABLE_PREFERENCE_MANAGEMENT: bool = _env_bool("ENABLE_PREFERENCE_MANAGEMENT", "True")
    ENABLE_PREFERENCE_VECTORS: bool = _env_bool("ENABLE_PREFERENCE_VECTORS", "True")
    ENABLE_TOPIC_MANAGEMENT: bool = _env_bool("ENABLE_TOPIC_MANAGEMENT", "True")
    DEFAULT_TOPIC_SLUG: str = os.environ.get("DEFAULT_TOPIC_SLUG", "default")
    DEFAULT_TOPIC_NAME: str = os.environ.get("DEFAULT_TOPIC_NAME", "Default")

    # Authentication
    ADMIN_EMAIL: str = os.environ.get("ADMIN_EMAIL", "admin@admin.com")
    ADMIN_PASSWORD: str = os.environ.get("ADMIN_PASSWORD", "adminadminadmin")
    AUTH_SECRET_KEY: str = os.environ.get("AUTH_SECRET_KEY", "")
    AUTH_TOKEN_TTL_SECONDS: int = int(os.environ.get("AUTH_TOKEN_TTL_SECONDS", 60 * 60 * 24 * 7))  # 7 days
    ADMIN_API_KEY: str = os.environ.get("ADMIN_API_KEY", "")
    AUTH_REQUIRED: bool = _env_bool("AUTH_REQUIRED", "True")

    # Database
    DATABASE_URL: str = os.environ.get("DATABASE_URL", "postgresql://postgres:postgres@postgres:5432/newsdb")
    # Legacy SQLite path kept only for automatic one-time migration into PostgreSQL
    SQLITE_PATH: str = os.environ.get("SQLITE_PATH", "/app/data/urls.db")

    # Embeddings (Cohere or OpenAI-compatible such as OpenAI / OpenRouter / Ollama / vLLM)
    EMBEDDING_PROVIDER: str = os.environ.get("EMBEDDING_PROVIDER", "cohere").lower()
    COHERE_API_KEY: str = os.environ.get("COHERE_API_KEY", "")
    EMBEDDING_API_KEY: str = os.environ.get("EMBEDDING_API_KEY", "")
    EMBEDDING_API_BASE: str = os.environ.get("EMBEDDING_API_BASE", "https://api.openai.com/v1")
    EMBEDDING_MODEL: str = os.environ.get("EMBEDDING_MODEL", "embed-multilingual-v3.0")
    EMBEDDING_BATCH_SIZE: int = int(os.environ.get("EMBEDDING_BATCH_SIZE", 32))
    VECTOR_DIMENSIONS: int = int(os.environ.get("VECTOR_DIMENSIONS", 1024))

    # Crawler Settings (RSS-first by default)
    CRAWLER_INTERVAL: int = int(os.environ.get("CRAWLER_INTERVAL", 3600))  # 1 hour in seconds
    CRAWLER_RSS_SCRAPE_FULL_TEXT: bool = _env_bool("CRAWLER_RSS_SCRAPE_FULL_TEXT", "False")
    NEWS_RETENTION_DAYS: int = int(os.environ.get("NEWS_RETENTION_DAYS", 30))  # Keep news for 30 days
    NEWS_MAX_ITEMS: int = int(os.environ.get("NEWS_MAX_ITEMS", 10000))  # Legacy global fallback
    NEWS_MAX_ITEMS_PER_TOPIC: int = int(os.environ.get("NEWS_MAX_ITEMS_PER_TOPIC", 5000))
    EMBED_TITLE_ONLY: bool = _env_bool("EMBED_TITLE_ONLY", "False")

    # Crawler Concurrency settings
    MAX_CONCURRENT_REQUESTS: int = int(os.environ.get("MAX_CONCURRENT_REQUESTS", 5))
    REQUEST_TIMEOUT: int = int(os.environ.get("REQUEST_TIMEOUT", 30))  # seconds

    # User agent for crawler
    USER_AGENT: str = os.environ.get(
        "USER_AGENT",
        "EmBird/0.4 (+https://github.com/cgast/embird)"
    )

    # Declarative Feed Packs directory
    FEEDS_DIR: str = os.environ.get("FEEDS_DIR", "feeds")
    AUTO_SYNC_FEEDS_ON_STARTUP: bool = _env_bool("AUTO_SYNC_FEEDS_ON_STARTUP", "False")

    # Visualization & Clustering Settings
    VISUALIZATION_TIME_RANGE: int = int(os.environ.get("VISUALIZATION_TIME_RANGE", 48))  # hours
    VISUALIZATION_SIMILARITY: float = float(os.environ.get("VISUALIZATION_SIMILARITY", 0.55))  # similarity threshold
    CLUSTERING_ALGORITHM: str = os.environ.get("CLUSTERING_ALGORITHM", "agglomerative").lower()  # agglomerative | transitive
    CLUSTERING_LINKAGE: str = os.environ.get("CLUSTERING_LINKAGE", "average").lower()  # average | complete
    CLUSTER_MIN_UNIQUE_SOURCES: int = int(os.environ.get("CLUSTER_MIN_UNIQUE_SOURCES", 2))

    # Hierarchical Clustering Settings
    SUBCLUSTER_ENABLED: bool = _env_bool("SUBCLUSTER_ENABLED", "True")
    SUBCLUSTER_MIN_SIZE: int = int(os.environ.get("SUBCLUSTER_MIN_SIZE", 5))
    SUBCLUSTER_SIMILARITY: float = float(os.environ.get("SUBCLUSTER_SIMILARITY", 0.70))
    SUBCLUSTER_MAX_SIZE: int = int(os.environ.get("SUBCLUSTER_MAX_SIZE", 10))

    # FAISS Settings
    FAISS_UPDATE_INTERVAL: int = int(os.environ.get("FAISS_UPDATE_INTERVAL", 3600))  # 1 hour in seconds
    FAISS_MAX_VECTORS: int = int(os.environ.get("FAISS_MAX_VECTORS", 10000))

    # Phase 2: LLM Story Synthesis (OpenAI-compatible: OpenAI, OpenRouter, Gemini, Ollama, vLLM)
    LLM_ENABLED: bool = _env_bool("LLM_ENABLED", "True")
    LLM_API_KEY: str = os.environ.get("LLM_API_KEY", "")
    LLM_BASE_URL: str = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1")
    LLM_MODEL: str = os.environ.get("LLM_MODEL", "gpt-4o-mini")
    LLM_TIMEOUT: int = int(os.environ.get("LLM_TIMEOUT", 60))
    LLM_MAX_CONCURRENCY: int = int(os.environ.get("LLM_MAX_CONCURRENCY", 3))
    LLM_TEMPERATURE: float = float(os.environ.get("LLM_TEMPERATURE", 0.2))

    # Phase 2: Edition Scheduling & Briefing Generation
    EDITION_AUTO_PUBLISH: bool = _env_bool("EDITION_AUTO_PUBLISH", "True")
    EDITION_SCHEDULE_HOURS: str = os.environ.get("EDITION_SCHEDULE_HOURS", "6,18")  # UTC hours (e.g. "12" or "6,18")
    EDITION_WINDOW_HOURS: int = int(os.environ.get("EDITION_WINDOW_HOURS", 24))
    EDITION_MIN_ARTICLES: int = int(os.environ.get("EDITION_MIN_ARTICLES", 2))
    EDITION_MIN_SOURCES: int = int(os.environ.get("EDITION_MIN_SOURCES", 2))
    EDITION_MAX_STORIES: int = int(os.environ.get("EDITION_MAX_STORIES", 15))
    EDITION_MAX_ARTICLES_PER_STORY: int = int(os.environ.get("EDITION_MAX_ARTICLES_PER_STORY", 12))
    EDITION_MAX_CHARS_PER_ARTICLE: int = int(os.environ.get("EDITION_MAX_CHARS_PER_ARTICLE", 800))
    EDITION_TIMELINE_LOOKBACK_DAYS: int = int(os.environ.get("EDITION_TIMELINE_LOOKBACK_DAYS", 7))
    EDITION_TIMELINE_SIMILARITY: float = float(os.environ.get("EDITION_TIMELINE_SIMILARITY", 0.78))
    PUBLIC_BASE_URL: str = os.environ.get("PUBLIC_BASE_URL", "http://localhost")

    def get_edition_schedule_hours(self) -> List[int]:
        """Parse EDITION_SCHEDULE_HOURS into a sorted list of valid UTC hours (0-23)."""
        hours: List[int] = []
        for part in self.EDITION_SCHEDULE_HOURS.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                hour = int(part)
                if 0 <= hour <= 23 and hour not in hours:
                    hours.append(hour)
            except ValueError:
                continue
        return sorted(hours) or [12]

    def __init__(self, **data):
        super().__init__(**data)
        # Ensure legacy SQLite directory exists if referenced
        sqlite_dir = Path(self.SQLITE_PATH).parent
        try:
            sqlite_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass


settings = Settings()
