"""Pluggable async embedding service supporting Cohere (multilingual) and OpenAI-compatible APIs."""
import asyncio
import logging
from typing import List, Optional

import cohere
import httpx
import numpy as np
from pgvector.sqlalchemy import Vector
from sqlalchemy import select

from app.config import settings
from app.models.topic import Topic
from app.services.db import AsyncSessionLocal
from app.services.faiss_service import get_faiss_service
from app.services.visualization import update_visualizations

logger = logging.getLogger(__name__)


class EmbeddingService:
    """Service for generating batched embeddings and running background vector/edition jobs."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        api_base: Optional[str] = None,
        batch_size: Optional[int] = None,
    ):
        self.provider = (provider or settings.EMBEDDING_PROVIDER or "cohere").lower()
        self.model = model or settings.EMBEDDING_MODEL
        self.api_base = (api_base or settings.EMBEDDING_API_BASE or "https://api.openai.com/v1").rstrip("/")
        self.batch_size = max(1, batch_size or settings.EMBEDDING_BATCH_SIZE)

        if self.provider == "cohere":
            self.api_key = api_key if api_key is not None else (settings.COHERE_API_KEY or settings.EMBEDDING_API_KEY)
        else:
            self.api_key = api_key if api_key is not None else (settings.EMBEDDING_API_KEY or settings.COHERE_API_KEY)

        self._cohere_client: Optional[cohere.Client] = None
        self.max_retries = 3
        self.retry_delay = 1.0
        self.max_text_length = 2048
        self.running = False

    def is_configured(self) -> bool:
        """Return True if the selected embedding provider has the credentials/endpoint it needs."""
        if self.provider == "cohere":
            return bool(self.api_key)
        # OpenAI-compatible local servers (Ollama, vLLM, TEI) may not require an API key
        return bool(self.api_base)

    def _get_cohere_client(self) -> cohere.Client:
        if not self.api_key:
            raise ValueError("Cohere API key is required when EMBEDDING_PROVIDER=cohere")
        if self._cohere_client is None:
            self._cohere_client = cohere.Client(self.api_key)
        return self._cohere_client

    def preprocess_text(self, text: str) -> str:
        """Normalize whitespace and cap length before embedding."""
        text = " ".join((text or "").split())
        if len(text) > self.max_text_length:
            text = text[: self.max_text_length] + "..."
        return text

    async def _embed_batch_cohere(self, texts: List[str], input_type: str) -> List[List[float]]:
        client = self._get_cohere_client()

        def _call():
            return client.embed(
                texts=texts,
                model=self.model,
                input_type=input_type,
                embedding_types=["float"],
            )

        response = await asyncio.to_thread(_call)
        if getattr(response, "response_type", None) == "embeddings_floats":
            return [list(v) for v in response.embeddings]
        return [list(v) for v in response.embeddings.float_]

    async def _embed_batch_openai_compat(self, texts: List[str]) -> List[List[float]]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload = {
            "model": self.model,
            "input": texts,
        }
        async with httpx.AsyncClient(timeout=settings.REQUEST_TIMEOUT) as client:
            response = await client.post(
                f"{self.api_base}/embeddings",
                headers=headers,
                json=payload,
            )
            response.raise_for_status()
            data = response.json()

        items = sorted(data.get("data", []), key=lambda item: item.get("index", 0))
        embeddings = [item["embedding"] for item in items]
        if len(embeddings) != len(texts):
            raise ValueError(f"Expected {len(texts)} embeddings, received {len(embeddings)}")
        return embeddings

    async def _embed_batch_with_retries(self, texts: List[str], input_type: str) -> Optional[List[List[float]]]:
        for attempt in range(self.max_retries):
            try:
                if self.provider == "cohere":
                    return await self._embed_batch_cohere(texts, input_type=input_type)
                return await self._embed_batch_openai_compat(texts)
            except Exception as exc:
                logger.warning(
                    f"Embedding API error ({self.provider}/{self.model}, attempt {attempt + 1}/{self.max_retries}): {exc}"
                )
                if attempt == self.max_retries - 1:
                    logger.error(f"Failed to generate embeddings after {self.max_retries} attempts: {exc}")
                    return None
                backoff = self.retry_delay * (2**attempt) if "rate" in str(exc).lower() or "429" in str(exc) else self.retry_delay
                await asyncio.sleep(backoff)
        return None

    async def get_embeddings(
        self,
        texts: List[str],
        input_type: str = "search_document",
    ) -> List[Optional[List[float]]]:
        """Generate embeddings for a list of texts in batches, preserving input order."""
        if not texts:
            return []
        if not self.is_configured():
            logger.warning(f"Embedding provider '{self.provider}' is not configured")
            return [None] * len(texts)

        results: List[Optional[List[float]]] = [None] * len(texts)
        valid_pairs = []
        for idx, raw_text in enumerate(texts):
            cleaned = self.preprocess_text(raw_text)
            if cleaned:
                valid_pairs.append((idx, cleaned))

        for start in range(0, len(valid_pairs), self.batch_size):
            chunk = valid_pairs[start : start + self.batch_size]
            chunk_texts = [t for _, t in chunk]
            chunk_embeddings = await self._embed_batch_with_retries(chunk_texts, input_type=input_type)
            if not chunk_embeddings:
                continue
            for (orig_idx, _), vector in zip(chunk, chunk_embeddings):
                results[orig_idx] = vector

        return results

    async def get_embedding(self, text: str, input_type: str = "search_document") -> Optional[List[float]]:
        """Get embedding for a single text with retries."""
        if not text:
            logger.warning("Empty text provided for embedding")
            return None
        embeddings = await self.get_embeddings([text], input_type=input_type)
        return embeddings[0] if embeddings else None

    def _validate_vector(self, vector_data) -> Optional[np.ndarray]:
        """Validate vector from database."""
        try:
            if isinstance(vector_data, Vector):
                vector = np.array(vector_data, dtype=np.float32)
            elif isinstance(vector_data, (list, np.ndarray)):
                vector = np.array(vector_data, dtype=np.float32)
            else:
                logger.error(f"Invalid vector type from database: {type(vector_data)}")
                return None

            if vector.shape != (settings.VECTOR_DIMENSIONS,):
                logger.error(f"Invalid vector dimensions from database: {vector.shape}")
                return None

            return vector

        except Exception as exc:
            logger.error(f"Error validating vector from database: {exc}")
            return None

    async def update_faiss_index(self):
        """Update FAISS index with recent vectors from PostgreSQL for all topics."""
        try:
            async with AsyncSessionLocal() as session:
                faiss_service = get_faiss_service()
                result = await session.execute(select(Topic))
                topics = result.scalars().all()

                for topic in topics:
                    await faiss_service.update_index(session, settings.VISUALIZATION_TIME_RANGE, topic_id=topic.id)

                logger.info("Successfully updated FAISS indexes for all topics")
        except Exception as exc:
            logger.error(f"Error updating FAISS index: {exc}")

    async def run_background_tasks(self):
        """Run background clustering, visualization, and scheduled edition tasks continuously."""
        self.running = True

        try:
            while self.running:
                logger.info("Running embedding service background tasks")

                await self.update_faiss_index()

                async with AsyncSessionLocal() as session:
                    result = await session.execute(select(Topic))
                    topics = result.scalars().all()

                for topic in topics:
                    try:
                        async with AsyncSessionLocal() as session:
                            await update_visualizations(session, topic_id=topic.id, language=topic.language or "en")
                    except Exception as exc:
                        logger.error(f"Error updating visualizations for topic {topic.id}: {exc}")

                # Publish any due scheduled editions (Phase 2)
                if settings.EDITION_AUTO_PUBLISH:
                    try:
                        from app.services.edition_service import publish_due_editions

                        async with AsyncSessionLocal() as session:
                            await publish_due_editions(session)
                    except Exception as exc:
                        logger.error(f"Error checking/publishing scheduled editions: {exc}")

                logger.info(f"Background tasks completed, sleeping for {settings.FAISS_UPDATE_INTERVAL} seconds")
                await asyncio.sleep(settings.FAISS_UPDATE_INTERVAL)

        except Exception as exc:
            logger.error(f"Error in background tasks: {exc}")
            self.running = False

    async def stop_background_tasks(self):
        """Stop background tasks."""
        self.running = False


# Global lazy instance (does not fail on import if API key is unset)
embedding_service = EmbeddingService()


async def start_background_tasks():
    """Start the background tasks."""
    await embedding_service.run_background_tasks()


async def stop_background_tasks():
    """Stop the background tasks."""
    await embedding_service.stop_background_tasks()


def get_embedding_service() -> EmbeddingService:
    """FastAPI dependency returning the global embedding service."""
    return embedding_service
