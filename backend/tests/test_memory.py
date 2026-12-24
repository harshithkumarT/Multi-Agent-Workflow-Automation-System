import math
import uuid
from types import SimpleNamespace

import pytest
from google.genai import types

from app.memory import (
    EMBEDDING_DIMENSIONS,
    GeminiEmbedder,
    HashEmbedder,
    PgVectorMemoryStore,
    get_memory_store,
    set_memory_store_for_tests,
)
from app.models import Memory, Task, User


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


def test_search_returns_k_results_when_other_users_hold_most_rows(db, store):
    task_a, task_b = make_task(db), make_task(db)
    for n in range(40):
        store.add(task_a.user_id, task_a.id, f"agent orchestration note {n}")
    for n in range(5):
        store.add(task_b.user_id, task_b.id, f"agent orchestration memo {n}")

    results = store.search(task_b.user_id, "agent orchestration", k=3)

    assert len(results) == 3
    assert all(result.startswith("agent orchestration memo") for result in results)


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
