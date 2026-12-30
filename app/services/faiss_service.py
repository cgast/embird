"""FAISS vector index and agglomerative/transitive clustering service with per-topic indexes."""
import logging
import traceback
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import faiss
import numpy as np
from sklearn.cluster import AgglomerativeClustering
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.news import NewsItem

logger = logging.getLogger(__name__)


def normalize_vectors(vectors: np.ndarray) -> np.ndarray:
    """L2-normalize a 2D array of vectors safely (avoiding division by zero)."""
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    norms = np.where(norms == 0, 1.0, norms)
    return (vectors / norms).astype(np.float32)


def compute_centroid(vectors: np.ndarray) -> np.ndarray:
    """Return L2-normalized centroid of a non-empty 2D array of unit vectors."""
    mean_vec = np.mean(vectors, axis=0).astype(np.float32)
    norm = float(np.linalg.norm(mean_vec))
    if norm > 0:
        return mean_vec / norm
    return mean_vec


def cluster_normalized_vectors(
    vectors: np.ndarray,
    news_ids: List[int],
    min_similarity: float,
    algorithm: Optional[str] = None,
    linkage: Optional[str] = None,
) -> Dict[int, List[dict]]:
    """Cluster normalized vectors into multi-item story groups.

    Uses agglomerative average/complete linkage on precomputed cosine distances
    by default to prevent single-linkage transitive "snowball" mega-clusters.
    Each returned item carries its cosine similarity to the cluster centroid.
    """
    n = len(news_ids)
    if n < 2:
        return {}

    algo = (algorithm or settings.CLUSTERING_ALGORITHM or "agglomerative").lower()
    link = (linkage or settings.CLUSTERING_LINKAGE or "average").lower()
    if link not in ("average", "complete", "single"):
        link = "average"

    if algo == "agglomerative":
        sim_matrix = np.clip(vectors @ vectors.T, -1.0, 1.0)
        dist_matrix = np.clip(1.0 - sim_matrix, 0.0, 2.0)
        np.fill_diagonal(dist_matrix, 0.0)
        distance_threshold = max(0.0, min(2.0, 1.0 - min_similarity))

        try:
            model = AgglomerativeClustering(
                n_clusters=None,
                metric="precomputed",
                linkage=link,
                distance_threshold=distance_threshold,
            )
        except TypeError:
            # Compatibility with older scikit-learn versions using `affinity`
            model = AgglomerativeClustering(
                n_clusters=None,
                affinity="precomputed",
                linkage=link,
                distance_threshold=distance_threshold,
            )

        labels = model.fit_predict(dist_matrix)
        groups: Dict[int, List[int]] = {}
        for idx, label in enumerate(labels):
            groups.setdefault(int(label), []).append(idx)

        clusters: Dict[int, List[dict]] = {}
        cluster_id = 0
        for member_indices in groups.values():
            if len(member_indices) < 2:
                continue
            member_vecs = vectors[member_indices]
            centroid = compute_centroid(member_vecs)
            sims = np.clip(member_vecs @ centroid, 0.0, 1.0)

            items = [
                {
                    "id": news_ids[idx],
                    "similarity": float(sim),
                    "_vec_idx": idx,
                }
                for idx, sim in zip(member_indices, sims)
            ]
            items.sort(key=lambda x: x["similarity"], reverse=True)
            clusters[cluster_id] = items
            cluster_id += 1
        return clusters

    # Legacy transitive-closure clustering
    dim = vectors.shape[1]
    temp_index = faiss.IndexFlatL2(dim)
    temp_index.add(vectors)
    max_l2_squared = 2.0 * (1.0 - min_similarity)

    clusters = {}
    used_indices = set()
    cluster_id = 0

    for i in range(n):
        if i in used_indices:
            continue
        D, I = temp_index.search(vectors[i : i + 1], n)
        similar_indices = set(int(x) for x in I[0][D[0] <= max_l2_squared] if x >= 0)
        if len(similar_indices) <= 1:
            continue

        growing = True
        while growing:
            before = len(similar_indices)
            for idx in list(similar_indices):
                D_new, I_new = temp_index.search(vectors[idx : idx + 1], n)
                similar_indices.update(int(x) for x in I_new[0][D_new[0] <= max_l2_squared] if x >= 0)
            growing = len(similar_indices) > before

        member_indices = [idx for idx in sorted(similar_indices) if idx not in used_indices]
        if len(member_indices) < 2:
            continue
        for idx in member_indices:
            used_indices.add(idx)

        member_vecs = vectors[member_indices]
        centroid = compute_centroid(member_vecs)
        sims = np.clip(member_vecs @ centroid, 0.0, 1.0)
        items = [
            {
                "id": news_ids[idx],
                "similarity": float(sim),
                "_vec_idx": idx,
            }
            for idx, sim in zip(member_indices, sims)
        ]
        items.sort(key=lambda x: x["similarity"], reverse=True)
        clusters[cluster_id] = items
        cluster_id += 1

    return clusters


class TopicIndex:
    """FAISS index and metadata for a single topic."""

    def __init__(self, dimension: int):
        self.dimension = dimension
        self.index = faiss.IndexFlatL2(dimension)
        self.news_ids: List[int] = []
        self.vectors: List[np.ndarray] = []
        self.last_update: Optional[datetime] = None


class FaissService:
    """Service for managing vector operations using FAISS, with per-topic indexes."""

    def __init__(self):
        self.dimension = settings.VECTOR_DIMENSIONS
        self.topic_indexes: Dict[int, TopicIndex] = {}

    def _get_topic_index(self, topic_id: int) -> TopicIndex:
        if topic_id not in self.topic_indexes:
            self.topic_indexes[topic_id] = TopicIndex(self.dimension)
        return self.topic_indexes[topic_id]

    def _normalize_vector(self, vector: np.ndarray) -> np.ndarray:
        norm = float(np.linalg.norm(vector))
        if norm == 0:
            return vector.astype(np.float32)
        return (vector / norm).astype(np.float32)

    async def update_index(self, db: AsyncSession, hours: int = 48, topic_id: Optional[int] = None):
        """Update the FAISS index with recent vectors from PostgreSQL."""
        try:
            time_filter = datetime.now(timezone.utc) - timedelta(hours=hours)
            stmt = select(NewsItem).filter(
                NewsItem.last_seen_at >= time_filter,
                NewsItem.embedding.is_not(None),
            )
            if topic_id is not None:
                stmt = stmt.filter(NewsItem.topic_id == topic_id)

            result = await db.execute(stmt)
            news_items = result.scalars().all()

            if not news_items:
                if topic_id is not None:
                    # Reset empty topic index cleanly
                    tindex = self._get_topic_index(topic_id)
                    tindex.index = faiss.IndexFlatL2(self.dimension)
                    tindex.news_ids = []
                    tindex.vectors = []
                    tindex.last_update = datetime.now(timezone.utc)
                    logger.warning(f"No news items found for indexing (topic_id={topic_id})")
                else:
                    logger.warning("No news items found for indexing")
                return

            items_by_topic: Dict[int, List[NewsItem]] = {}
            for item in news_items:
                items_by_topic.setdefault(item.topic_id, []).append(item)

            for tid, items in items_by_topic.items():
                tindex = self._get_topic_index(tid)
                tindex.index = faiss.IndexFlatL2(self.dimension)
                tindex.news_ids = []
                tindex.vectors = []

                for item in items:
                    try:
                        vector = np.array(item.embedding, dtype=np.float32)
                        if vector.shape != (self.dimension,):
                            logger.error(f"Invalid vector shape for news item {item.id}: {vector.shape}")
                            continue
                        vector = self._normalize_vector(vector)
                        tindex.vectors.append(vector)
                        tindex.news_ids.append(item.id)
                    except Exception as exc:
                        logger.error(f"Error processing vector for news item {item.id}: {exc}")
                        continue

                if not tindex.vectors:
                    logger.warning(f"No valid vectors found for indexing (topic_id={tid})")
                    continue

                vectors_array = np.array(tindex.vectors, dtype=np.float32)
                tindex.index.add(vectors_array)
                tindex.last_update = datetime.now(timezone.utc)
                logger.info(f"Updated FAISS index for topic {tid} with {len(tindex.vectors)} vectors")

        except Exception as exc:
            logger.error(f"Error updating FAISS index: {exc}\n{traceback.format_exc()}")
            raise

    async def _ensure_index_fresh(self, db: AsyncSession, hours: int, topic_id: int) -> TopicIndex:
        tindex = self._get_topic_index(topic_id)
        now = datetime.now(timezone.utc)
        if not tindex.last_update or (now - tindex.last_update) > timedelta(hours=1):
            await self.update_index(db, hours, topic_id)
            tindex = self._get_topic_index(topic_id)
        return tindex

    async def get_clusters(
        self,
        db: AsyncSession,
        hours: int,
        min_similarity: float,
        topic_id: int = 1,
    ) -> Dict[int, List[dict]]:
        """Get flat news clusters for a specific topic."""
        try:
            tindex = await self._ensure_index_fresh(db, hours, topic_id)
            if tindex.index.ntotal == 0 or not tindex.vectors:
                logger.warning(f"No vectors in FAISS index for topic {topic_id}")
                return {}

            vectors_array = np.array(tindex.vectors, dtype=np.float32)
            raw_clusters = cluster_normalized_vectors(
                vectors_array,
                tindex.news_ids,
                min_similarity=min_similarity,
            )

            cleaned: Dict[int, List[dict]] = {}
            for cid, items in raw_clusters.items():
                cleaned[cid] = [
                    {"id": item["id"], "similarity": item["similarity"]}
                    for item in items
                ]

            logger.info(
                f"Generated {len(cleaned)} clusters for topic {topic_id} "
                f"(algorithm={settings.CLUSTERING_ALGORITHM})"
            )
            return cleaned

        except Exception as exc:
            logger.error(f"Error getting clusters: {exc}\n{traceback.format_exc()}")
            raise

    def _split_cluster(
        self,
        cluster_items: List[dict],
        cluster_indices: List[int],
        similarity_threshold: float,
        topic_id: int = 1,
    ) -> List[Tuple[List[dict], List[int]]]:
        """Split a cluster into tighter subclusters at the given similarity threshold."""
        if len(cluster_items) < 2:
            return [(cluster_items, cluster_indices)]

        tindex = self._get_topic_index(topic_id)
        cluster_vectors = np.array([tindex.vectors[idx] for idx in cluster_indices], dtype=np.float32)
        local_ids = list(range(len(cluster_items)))

        grouped = cluster_normalized_vectors(
            cluster_vectors,
            local_ids,
            min_similarity=similarity_threshold,
        )

        used_local = set()
        subclusters: List[Tuple[List[dict], List[int]]] = []
        for items in grouped.values():
            sub_items = []
            sub_indices = []
            for entry in items:
                local_idx = entry["id"]
                used_local.add(local_idx)
                sub_items.append(cluster_items[local_idx])
                sub_indices.append(cluster_indices[local_idx])
            if sub_items:
                subclusters.append((sub_items, sub_indices))

        # Preserve singletons so no articles are dropped during splitting
        for local_idx in range(len(cluster_items)):
            if local_idx not in used_local:
                subclusters.append(([cluster_items[local_idx]], [cluster_indices[local_idx]]))

        return subclusters

    def _recursive_subcluster(
        self,
        cluster_items: List[dict],
        cluster_indices: List[int],
        similarity_threshold: float,
        max_cluster_size: int,
        topic_id: int = 1,
        similarity_step: float = 0.05,
        max_similarity: float = 0.95,
        depth: int = 0,
        max_depth: int = 5,
    ) -> dict:
        """Recursively split oversized clusters into finer-grained subclusters."""
        if len(cluster_items) <= max_cluster_size or depth >= max_depth:
            return {"items": cluster_items, "subclusters": None}

        subclusters = None
        current_threshold = similarity_threshold
        while current_threshold <= max_similarity:
            result = self._split_cluster(cluster_items, cluster_indices, current_threshold, topic_id)
            if len(result) > 1:
                subclusters = result
                break
            current_threshold = round(current_threshold + similarity_step, 2)

        if subclusters is None:
            return {"items": cluster_items, "subclusters": None}

        next_threshold = round(current_threshold + similarity_step, 2)
        children = [
            self._recursive_subcluster(
                sub_items,
                sub_indices,
                next_threshold,
                max_cluster_size,
                topic_id,
                similarity_step,
                max_similarity,
                depth + 1,
                max_depth,
            )
            for sub_items, sub_indices in subclusters
        ]
        return {"items": cluster_items, "subclusters": children}

    async def get_hierarchical_clusters(
        self,
        db: AsyncSession,
        hours: int,
        min_similarity: float,
        subcluster_min_size: int,
        subcluster_similarity: float,
        max_cluster_size: int = 10,
        topic_id: int = 1,
    ) -> Dict[int, dict]:
        """Get hierarchical news clusters using agglomerative (or transitive) similarity clustering."""
        try:
            tindex = await self._ensure_index_fresh(db, hours, topic_id)
            if tindex.index.ntotal == 0 or not tindex.vectors:
                logger.warning(f"No vectors in FAISS index for topic {topic_id}")
                return {}

            vectors_array = np.array(tindex.vectors, dtype=np.float32)
            raw_clusters = cluster_normalized_vectors(
                vectors_array,
                tindex.news_ids,
                min_similarity=min_similarity,
            )

            hierarchical_clusters: Dict[int, dict] = {}
            for cluster_id, raw_items in raw_clusters.items():
                cluster_items = [
                    {"id": item["id"], "similarity": item["similarity"]}
                    for item in raw_items
                ]
                cluster_indices_list = [item["_vec_idx"] for item in raw_items]

                if len(cluster_items) >= subcluster_min_size:
                    tree = self._recursive_subcluster(
                        cluster_items,
                        cluster_indices_list,
                        subcluster_similarity,
                        max_cluster_size,
                        topic_id,
                    )
                    subclusters = tree.get("subclusters")
                else:
                    subclusters = None

                hierarchical_clusters[cluster_id] = {
                    "items": cluster_items,
                    "subclusters": subclusters,
                }

            logger.info(
                f"Generated {len(hierarchical_clusters)} hierarchical clusters for topic {topic_id} "
                f"(algorithm={settings.CLUSTERING_ALGORITHM})"
            )
            return hierarchical_clusters

        except Exception as exc:
            logger.error(f"Error getting hierarchical clusters: {exc}\n{traceback.format_exc()}")
            raise

    async def search_similar(
        self,
        db: AsyncSession,
        vector: np.ndarray,
        k: int = 10,
        min_similarity: float = 0.5,
        topic_id: int = 1,
    ) -> List[Tuple[int, float]]:
        """Search for similar vectors within a topic."""
        try:
            tindex = self._get_topic_index(topic_id)
            if tindex.index.ntotal == 0:
                return []

            query = self._normalize_vector(vector).reshape(1, -1)
            D, I = tindex.index.search(query, min(k, tindex.index.ntotal))

            results = []
            for i, idx in enumerate(I[0]):
                if idx != -1:
                    similarity = 1.0 - (float(D[0][i]) / 2.0)
                    if similarity >= min_similarity:
                        results.append((tindex.news_ids[idx], similarity))
            return results

        except Exception as exc:
            logger.error(f"Error searching similar vectors: {exc}\n{traceback.format_exc()}")
            raise


faiss_service = FaissService()


def get_faiss_service() -> FaissService:
    """Get the global FAISS service instance."""
    return faiss_service
