"""Long-term memory: what a user's past tasks found, searchable by meaning.

Memory is best-effort. If embedding or the database fails, `add` logs and returns
False, and `search` returns [], so a task never fails because of memory.
"""

import hashlib
import logging
import math
import re
import uuid
from functools import cached_property, lru_cache
from typing import Any, Literal, Protocol

from celery.exceptions import SoftTimeLimitExceeded
from google import genai
from google.genai import types
from pgvector.sqlalchemy import Vector
from sqlalchemy import Select, bindparam, exists, select, text
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import sync_session
from app.models import EMBEDDING_DIMENSIONS, Memory

__all__ = [
    "EMBEDDING_DIMENSIONS",
    "Embedder",
    "GeminiEmbedder",
    "HashEmbedder",
    "MemoryStore",
    "PgVectorMemoryStore",
    "get_memory_store",
    "nearest_query",
    "set_memory_store_for_tests",
]

type Purpose = Literal["document", "query"]

GEMINI_EMBEDDING_MODEL = "gemini-embedding-001"
GEMINI_TIMEOUT_MS = 15_000
TASK_TYPES: dict[str, str] = {"document": "RETRIEVAL_DOCUMENT", "query": "RETRIEVAL_QUERY"}
# hnsw.iterative_scan arrived in pgvector 0.8.0.
ITERATIVE_SCAN_MIN_VERSION = (0, 8, 0)

logger = logging.getLogger(__name__)


class Embedder(Protocol):
    def embed(self, texts: list[str], *, purpose: Purpose = "document") -> list[list[float]]:
        """One unit-length vector of EMBEDDING_DIMENSIONS floats per text. `purpose`
        says whether the texts are stored ("document") or searched with ("query")."""
        ...


class MemoryStore(Protocol):
    def add(self, user_id: uuid.UUID, task_id: uuid.UUID, content: str) -> bool:
        """Store a memory; returns whether it was stored."""
        ...

    def search(self, user_id: uuid.UUID, query: str, k: int = 3) -> list[str]: ...

    def has_task(self, task_id: uuid.UUID) -> bool:
        """Whether a memory of this task is already stored."""
        ...


def normalise(vector: list[float]) -> list[float]:
    norm = math.sqrt(math.fsum(x * x for x in vector))
    return [x / norm for x in vector] if norm else vector


class GeminiEmbedder:
    def __init__(self, settings: Settings, *, client: Any = None) -> None:
        self._api_key = settings.gemini_api_key
        if client is not None:
            self.client = client

    @cached_property
    def client(self) -> genai.Client:
        # Built on first use: a missing key then fails a call (which memory
        # tolerates) instead of failing at start-up.
        return genai.Client(
            api_key=self._api_key, http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS)
        )

    def embed(self, texts: list[str], *, purpose: Purpose = "document") -> list[list[float]]:
        response = self.client.models.embed_content(
            model=GEMINI_EMBEDDING_MODEL,
            contents=texts,
            config=types.EmbedContentConfig(
                task_type=TASK_TYPES[purpose], output_dimensionality=EMBEDDING_DIMENSIONS
            ),
        )
        vectors = [list(embedding.values or []) for embedding in response.embeddings or []]
        if len(vectors) != len(texts):
            raise ValueError(f"asked for {len(texts)} embeddings, got {len(vectors)}")
        for vector in vectors:
            if len(vector) != EMBEDDING_DIMENSIONS:
                raise ValueError(f"expected {EMBEDDING_DIMENSIONS} dimensions, got {len(vector)}")
        # Below full width, Gemini vectors are not unit length.
        return [normalise(vector) for vector in vectors]


class HashEmbedder:
    """Deterministic bag-of-words hashing, for tests. Shared words mean similar vectors."""

    def embed(self, texts: list[str], *, purpose: Purpose = "document") -> list[list[float]]:
        return [self._embed_one(text) for text in texts]

    @staticmethod
    def _embed_one(text: str) -> list[float]:
        vector = [0.0] * EMBEDDING_DIMENSIONS
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            digest = int.from_bytes(hashlib.blake2b(word.encode(), digest_size=8).digest())
            vector[digest % EMBEDDING_DIMENSIONS] += 1.0 if digest >> 63 else -1.0
        return normalise(vector)


def parse_version(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version)[:3])


def vector_version(session: Session) -> str | None:
    return session.scalar(text("SELECT extversion FROM pg_extension WHERE extname = 'vector'"))


def nearest_query(user_id: uuid.UUID, embedding: list[float], k: int) -> Select[tuple[str]]:
    """The k memories of `user_id` closest to `embedding`, nearest first."""
    query_embedding = bindparam("query_embedding", embedding, type_=Vector(EMBEDDING_DIMENSIONS))
    distance = Memory.embedding.cosine_distance(query_embedding).label("distance")
    nearest = (
        select(Memory.content, distance)
        .where(Memory.user_id == user_id)
        .order_by(distance)
        .limit(k)
        .cte("nearest")
        .prefix_with("MATERIALIZED")
    )
    # relaxed_order may return rows slightly out of order. Materialising the scan
    # and sorting on `distance + 0` stops Postgres from dropping the re-sort as
    # redundant (as the pgvector README advises for iterative scans).
    return select(nearest.c.content).order_by(nearest.c.distance + 0)


class PgVectorMemoryStore:
    def __init__(self, embedder: Embedder) -> None:
        self.embedder = embedder
        self._iterative_scan: bool | None = None

    def add(self, user_id: uuid.UUID, task_id: uuid.UUID, content: str) -> bool:
        content = content.strip()
        if not content:
            return False
        try:
            [embedding] = self.embedder.embed([content], purpose="document")
            with sync_session() as session:
                session.add(
                    Memory(user_id=user_id, task_id=task_id, content=content, embedding=embedding)
                )
                session.commit()
            return True
        except SoftTimeLimitExceeded:
            raise  # the job's time limit: let the segment stop
        except Exception:
            logger.warning("could not save memory", exc_info=True)
            return False

    def has_task(self, task_id: uuid.UUID) -> bool:
        try:
            with sync_session() as session:
                found = session.scalar(select(exists().where(Memory.task_id == task_id)))
                session.commit()
            return bool(found)
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            logger.warning("could not check for an existing memory", exc_info=True)
            return False

    def search(self, user_id: uuid.UUID, query: str, k: int = 3) -> list[str]:
        if not query.strip() or k < 1:
            return []
        try:
            [embedding] = self.embedder.embed([query], purpose="query")
            with sync_session() as session:
                if self._supports_iterative_scan(session):
                    # Keep scanning the HNSW graph until k rows survive the user
                    # filter, instead of stopping at ef_search candidates.
                    session.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
                rows = session.scalars(nearest_query(user_id, embedding, k)).all()
                session.commit()
            return list(rows)
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            logger.warning("memory search failed", exc_info=True)
            return []

    def _supports_iterative_scan(self, session: Session) -> bool:
        if self._iterative_scan is None:
            version = vector_version(session)
            self._iterative_scan = (
                version is not None and parse_version(version) >= ITERATIVE_SCAN_MIN_VERSION
            )
        return self._iterative_scan


_override: MemoryStore | None = None


@lru_cache
def _default_store() -> PgVectorMemoryStore:
    return PgVectorMemoryStore(GeminiEmbedder(get_settings()))


def get_memory_store() -> MemoryStore:
    return _override if _override is not None else _default_store()


def set_memory_store_for_tests(store: MemoryStore | None) -> None:
    """Make get_memory_store() return `store`; None restores the real store."""
    global _override
    _override = store
