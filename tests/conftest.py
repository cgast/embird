"""Shared pytest fixtures for testing EmBird Phases 1 & 2 against an in-memory async SQLite database."""
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

# Ensure project root is on sys.path and set test-safe defaults before importing app
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("VECTOR_DIMENSIONS", "8")
os.environ.setdefault("AUTH_SECRET_KEY", "test-secret-key-for-embird")
os.environ.setdefault("ADMIN_EMAIL", "admin@test.local")
os.environ.setdefault("ADMIN_PASSWORD", "supersecret")
os.environ.setdefault("ADMIN_API_KEY", "test-static-api-key")
os.environ.setdefault("AUTH_REQUIRED", "true")
os.environ.setdefault("LLM_ENABLED", "false")

import numpy as np
import pytest
import pytest_asyncio
from pgvector.sqlalchemy import Vector
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker


@compiles(Vector, "sqlite")
def _compile_vector_sqlite(element, compiler, **kw):
    return "TEXT"


# Patch Vector bind/result processors for SQLite so lists/ndarrays round-trip cleanly
_orig_bind = Vector.bind_processor
_orig_result = Vector.result_processor


def _sqlite_friendly_bind(self, dialect):
    if dialect.name == "sqlite":
        def process(value):
            if value is None:
                return None
            if isinstance(value, np.ndarray):
                return json.dumps(value.tolist())
            return json.dumps(list(value))
        return process
    return _orig_bind(self, dialect)


def _sqlite_friendly_result(self, dialect, coltype):
    if dialect.name == "sqlite":
        def process(value):
            if value is None:
                return None
            if isinstance(value, str):
                return np.array(json.loads(value), dtype=np.float32)
            return np.array(value, dtype=np.float32)
        return process
    return _orig_result(self, dialect, coltype)


Vector.bind_processor = _sqlite_friendly_bind
Vector.result_processor = _sqlite_friendly_result

# Provide a lightweight newspaper stub if newspaper3k isn't installed in test env
if "newspaper" not in sys.modules:
    class _DummyArticle:
        def __init__(self, url=""):
            self.url = url
            self.title = ""
            self.text = ""
        def set_html(self, html):
            pass
        def parse(self):
            pass

    sys.modules["newspaper"] = SimpleNamespace(Article=_DummyArticle)
    sys.modules["newspaper.article"] = SimpleNamespace(ArticleException=Exception)


from app.models import Base  # noqa: E402


@pytest_asyncio.fixture
async def db_session():
    """Yield an isolated in-memory async SQLite session with all EmBird tables created."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)

    async with engine.begin() as conn:
        def _create_tables(sync_conn):
            # Create tables without PostgreSQL-specific ivfflat indexes
            for table in Base.metadata.sorted_tables:
                orig_indexes = list(table.indexes)
                pg_only = [
                    idx for idx in orig_indexes
                    if idx.dialect_options.get("postgresql", {}).get("using") == "ivfflat"
                ]
                for idx in pg_only:
                    table.indexes.discard(idx)
                try:
                    table.create(sync_conn, checkfirst=True)
                finally:
                    for idx in pg_only:
                        table.indexes.add(idx)

        await conn.run_sync(_create_tables)

    SessionLocal = sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as session:
        yield session

    await engine.dispose()
