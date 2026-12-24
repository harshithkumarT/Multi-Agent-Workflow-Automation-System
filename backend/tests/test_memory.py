import math
import random
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from google.genai import types
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError

from app import memory
from app.db import get_sync_engine, sync_session
from app.memory import (
    EMBEDDING_DIMENSIONS,
    GeminiEmbedder,
    HashEmbedder,
    PgVectorMemoryStore,
    get_memory_store,
    nearest_query,
    set_memory_store_for_tests,
)
from app.models import Memory, Task, User

# Push the planner onto the HNSW index even for a small table, with iterative scans
# off (the default before pgvector 1.0). With more close matches for other users
# than ef_search (40) candidates, the user filter then starves the scan unless
# search() turns iterative scans on itself.
FORCE_HNSW = (
    "SET LOCAL enable_seqscan = off",
    "SET LOCAL enable_bitmapscan = off",
    "SET LOCAL enable_sort = off",
    "SET LOCAL hnsw.iterative_scan = off",
)


@contextmanager
def hnsw_session():
    with sync_session() as session:
        for statement in FORCE_HNSW:
            session.execute(text(statement))
        yield session


@pytest.fixture
def force_hnsw(monkeypatch):
    monkeypatch.setattr(memory, "sync_session", hnsw_session)


def vector_literal(vector: list[float]) -> str:
    return "[" + ",".join(map(str, vector)) + "]"


def make_task(db) -> Task:
    user = User(email=f"{uuid.uuid4()}@example.com", password_hash="x")
    db.add(user)
    db.flush()
    task = Task(user_id=user.id, prompt="p", recipient_email="r@example.com")
    db.add(task)
    db.commit()
    return task


@pytest.fixture
def store() -> PgVectorMemoryStore:
    return PgVectorMemoryStore(HashEmbedder())


class BrokenEmbedder:
    def embed(self, texts, *, purpose="document"):
        raise RuntimeError("embedding provider down")


def test_hash_embedder_is_deterministic_normalised_and_768_wide():
    embedder = HashEmbedder()
    [first, second] = embedder.embed(["LangGraph agents", "langgraph   AGENTS!"])

    assert len(first) == EMBEDDING_DIMENSIONS == 768
    assert math.isclose(math.fsum(x * x for x in first), 1.0)
    assert first == second


def test_search_ranks_the_most_similar_memory_first(db, store):
    task = make_task(db)
    store.add(task.user_id, task.id, "compared LangGraph and CrewAI for agent orchestration")
    store.add(task.user_id, task.id, "quarterly sales figures for the northern region")

    results = store.search(task.user_id, "agent frameworks LangGraph")

    assert results[0] == "compared LangGraph and CrewAI for agent orchestration"
    assert len(results) == 2


def test_search_never_returns_another_users_memories(db, store):
    task_a, task_b = make_task(db), make_task(db)
    store.add(task_a.user_id, task_a.id, "compared LangGraph and CrewAI for agent orchestration")

    assert store.search(task_b.user_id, "agent frameworks LangGraph") == []
    assert store.search(task_a.user_id, "agent frameworks LangGraph") != []


def unit(vector: list[float]) -> list[float]:
    norm = math.sqrt(math.fsum(x * x for x in vector))
    return [x / norm for x in vector]


class Neighbourhood:
    """Dense vectors around one query vector, from a fixed seed.

    Bag-of-words test vectors are too regular for HNSW: rows that are all equally
    far from each other get pruned out of the graph and become unreachable.
    """

    def __init__(self, seed: int = 7) -> None:
        self.rng = random.Random(seed)
        self.query = unit([self.rng.gauss(0, 1) for _ in range(EMBEDDING_DIMENSIONS)])

    def near(self, spread: float) -> list[float]:
        scale = spread / math.sqrt(EMBEDDING_DIMENSIONS)
        return unit([x + scale * self.rng.gauss(0, 1) for x in self.query])

    def embed(self, texts, *, purpose="document"):
        return [self.query for _ in texts]


def fill_other_users_and_mine(db, neighbourhood: Neighbourhood) -> Task:
    """100 close matches for user A; 5 weaker ones for user B, each weaker than the last."""
    task_a, task_b = make_task(db), make_task(db)
    for n in range(100):
        db.add(
            Memory(
                user_id=task_a.user_id,
                task_id=task_a.id,
                content=f"a{n}",
                embedding=neighbourhood.near(0.5),
            )
        )
    for n in range(5):
        db.add(
            Memory(
                user_id=task_b.user_id,
                task_id=task_b.id,
                content=f"b{n}",
                embedding=neighbourhood.near(1.0 + 0.2 * n),
            )
        )
    db.commit()
    return task_b


@pytest.fixture
def neighbourhood() -> Neighbourhood:
    return Neighbourhood()


def test_search_returns_k_results_in_order_on_the_hnsw_path(db, neighbourhood, force_hnsw):
    task_b = fill_other_users_and_mine(db, neighbourhood)
    store = PgVectorMemoryStore(neighbourhood)

    results = store.search(task_b.user_id, "anything", k=3)

    assert results == ["b0", "b1", "b2"]


def test_search_query_uses_the_hnsw_index_and_sorts_after_the_scan(db, neighbourhood):
    task_b = fill_other_users_and_mine(db, neighbourhood)
    embedding = neighbourhood.query
    query = nearest_query(task_b.user_id, embedding, 3)

    with hnsw_session() as session:
        compiled = query.compile(session.get_bind())
        params = {**compiled.params, "query_embedding": vector_literal(embedding)}
        plan = [
            row[0] for row in session.connection().exec_driver_sql(f"EXPLAIN {compiled}", params)
        ]
        session.rollback()

    assert plan[0].startswith("Sort")
    assert "distance + " in plan[1]
    assert any("Index Scan using ix_memories_embedding" in line for line in plan)


def test_search_skips_iterative_scan_on_pgvector_before_0_8(db, neighbourhood, monkeypatch):
    task_b = fill_other_users_and_mine(db, neighbourhood)
    store = PgVectorMemoryStore(neighbourhood)
    monkeypatch.setattr(memory, "vector_version", lambda session: "0.7.4")
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(get_sync_engine(), "before_cursor_execute", record)
    try:
        results = store.search(task_b.user_id, "anything", k=3)
    finally:
        event.remove(get_sync_engine(), "before_cursor_execute", record)

    assert len(results) == 3
    assert statements
    assert not any("iterative_scan" in statement for statement in statements)


@contextmanager
def broken_session():
    raise OperationalError("SELECT 1", {}, Exception("database is down"))
    yield


def test_database_failure_is_tolerated(db, store, monkeypatch, caplog):
    task = make_task(db)
    monkeypatch.setattr(memory, "sync_session", broken_session)

    store.add(task.user_id, task.id, "something worth remembering")
    assert store.search(task.user_id, "something") == []
    messages = [record.getMessage() for record in caplog.records]
    assert messages == ["could not save memory", "memory search failed"]


def test_search_on_an_empty_store_returns_nothing(db, store):
    assert store.search(uuid.uuid4(), "anything") == []


def test_memory_is_best_effort_when_the_embedder_fails(db, caplog):
    task = make_task(db)
    broken = PgVectorMemoryStore(BrokenEmbedder())

    broken.add(task.user_id, task.id, "something worth remembering")
    assert broken.search(task.user_id, "something") == []
    assert db.query(Memory).count() == 0
    assert "embedding provider down" in caplog.text


def test_add_ignores_blank_content(db, store):
    task = make_task(db)
    store.add(task.user_id, task.id, "   ")
    assert db.query(Memory).count() == 0


class FakeGenai:
    def __init__(self, values: list[list[float]]):
        self.values = values
        self.requests: list[dict] = []
        self.models = SimpleNamespace(embed_content=self.embed_content)

    def embed_content(self, *, model, contents, config):
        self.requests.append({"model": model, "contents": contents, "config": config})
        return types.EmbedContentResponse(
            embeddings=[types.ContentEmbedding(values=v) for v in self.values]
        )


def test_gemini_embedder_requests_768_dimensions_per_purpose_and_normalises(settings):
    fake = FakeGenai([[3.0, 4.0] + [0.0] * 766])
    embedder = GeminiEmbedder(settings, client=fake)

    [document] = embedder.embed(["a memory"])
    [query] = embedder.embed(["a question"], purpose="query")

    assert document[:2] == pytest.approx([0.6, 0.8])
    assert query[:2] == pytest.approx([0.6, 0.8])
    first, second = fake.requests
    assert first["model"] == "gemini-embedding-001"
    assert first["contents"] == ["a memory"]
    assert first["config"].output_dimensionality == 768
    assert first["config"].task_type == "RETRIEVAL_DOCUMENT"
    assert second["config"].task_type == "RETRIEVAL_QUERY"


def test_gemini_embedder_rejects_vectors_of_the_wrong_width(settings):
    embedder = GeminiEmbedder(settings, client=FakeGenai([[1.0, 2.0]]))
    with pytest.raises(ValueError, match="768"):
        embedder.embed(["text"])


def test_get_memory_store_returns_the_test_override(store):
    set_memory_store_for_tests(store)
    try:
        assert get_memory_store() is store
    finally:
        set_memory_store_for_tests(None)


def test_has_task_reports_whether_a_task_is_remembered(db, store):
    task = make_task(db)
    assert store.has_task(task.id) is False

    store.add(task.user_id, task.id, "remembered")

    assert store.has_task(task.id) is True


def test_has_task_is_false_when_the_database_fails(db, store, monkeypatch):
    monkeypatch.setattr(memory, "sync_session", broken_session)
    assert store.has_task(uuid.uuid4()) is False


class TimeLimitedEmbedder:
    def embed(self, texts, *, purpose):
        from celery.exceptions import SoftTimeLimitExceeded

        raise SoftTimeLimitExceeded()


@pytest.mark.parametrize("call", ["add", "search"])
def test_a_job_time_limit_is_never_swallowed(db, call):
    from celery.exceptions import SoftTimeLimitExceeded

    task = make_task(db)
    store = PgVectorMemoryStore(TimeLimitedEmbedder())

    with pytest.raises(SoftTimeLimitExceeded):
        if call == "add":
            store.add(task.user_id, task.id, "something")
        else:
            store.search(task.user_id, "something")


def test_has_task_never_swallows_a_job_time_limit(db, store, monkeypatch):
    from celery.exceptions import SoftTimeLimitExceeded

    @contextmanager
    def timed_out():
        raise SoftTimeLimitExceeded()
        yield

    monkeypatch.setattr(memory, "sync_session", timed_out)

    with pytest.raises(SoftTimeLimitExceeded):
        store.has_task(uuid.uuid4())
