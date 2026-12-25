"""Hand-off to a human when the agents are unsure, and what the trace says about each step."""

import uuid

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from sqlalchemy import select, update

from app import worker
from app.llm import FakeLLM, ToolCall, ToolTurn, record_usage, set_llm_for_tests
from app.mailer import set_mailer_for_tests
from app.memory import HashEmbedder, PgVectorMemoryStore, set_memory_store_for_tests
from app.models import (
    Approval,
    ApprovalStatus,
    Memory,
    SideEffect,
    Task,
    TaskEvent,
    TaskStatus,
    User,
)
from app.tools.sanitize import wrap_untrusted
from app.workflow import nodes
from app.workflow.graph import build_graph
from app.workflow.nodes import Draft, Plan, Review
from app.workflow.runner import resume_decision, run_segment
from app.workflow.sender import ApprovalMissing, sender
from app.workflow.state import new_state

QUESTION = "Which Mercury do you mean: the planet or the element?"
NEW_STATE_KEYS = {
    "assumptions",
    "clarifying_question",
    "clarification",
    "clarification_count",
    "clarification_question",
    "clarification_answer",
    "review_doubt",
    "tool_calls",
    "tool_failures",
    "open_questions",
}


def plan(question: str | None = None, **fields) -> Plan:
    return Plan(steps=["search", "write"], clarifying_question=question, **fields)


def search(query: str = "q", id: str = "call-1") -> ToolCall:
    return ToolCall(id=id, name="web_search", arguments={"query": query})


def research(findings: str = "The findings.") -> list:
    return [ToolTurn(text=None, tool_calls=[search()]), ToolTurn(text=findings)]


def draft(**fields) -> Draft:
    return Draft(**{"report": "# Report", "email_subject": "S", "email_body": "B", **fields})


def script(**overrides) -> dict[str, list]:
    return {
        "planner": [plan()],
        "researcher": research(),
        "reviewer": [Review(verdict="approve", feedback="good", confidence="high")],
        "executor": [draft()],
        **overrides,
    }


class MeteredLLM(FakeLLM):
    """Records usage like the real client: 1000 tokens in and 100 out per call."""

    def _next(self, method, agent, **arguments):
        record_usage(
            task_id=arguments["task_id"],
            agent=agent,
            model="openai/gpt-oss-120b",
            input_tokens=1000,
            output_tokens=100,
            latency_ms=1,
        )
        return super()._next(method, agent, **arguments)


@pytest.fixture
def task(db) -> Task:
    user = User(email=f"{uuid.uuid4()}@example.com", password_hash="x")
    db.add(user)
    db.flush()
    task = Task(user_id=user.id, prompt="Tell me about Mercury", recipient_email="b@example.com")
    db.add(task)
    db.commit()
    return task


@pytest.fixture(autouse=True)
def memory_store():
    store = PgVectorMemoryStore(HashEmbedder())
    set_memory_store_for_tests(store)
    yield store
    set_memory_store_for_tests(None)


@pytest.fixture(autouse=True)
def tool_results(monkeypatch) -> list[str]:
    """Results the next tool calls answer with; a page with one link once they run out."""
    queue: list[str] = []

    def fake_run_tool(name: str, arguments: dict) -> str:
        return queue.pop(0) if queue else wrap_untrusted("s", "Mercury https://x.dev")

    monkeypatch.setattr(nodes, "run_tool", fake_run_tool)
    return queue


@pytest.fixture(autouse=True)
def outbox():
    sent: list[dict] = []
    set_mailer_for_tests(lambda **message: sent.append(message))
    yield sent
    set_mailer_for_tests(None)
    set_llm_for_tests(None)


def install(script: dict[str, list], kind: type[FakeLLM] = FakeLLM) -> FakeLLM:
    llm = kind(script)
    set_llm_for_tests(llm)
    return llm


def approvals(db, task) -> list[Approval]:
    db.expire_all()
    query = select(Approval).where(Approval.task_id == task.id).order_by(Approval.created_at)
    return list(db.scalars(query))


def events(db, task, type: str, agent: str | None = None) -> list[dict]:
    db.expire_all()
    query = select(TaskEvent).where(TaskEvent.task_id == task.id, TaskEvent.type == type)
    return [
        e.payload
        for e in db.scalars(query.order_by(TaskEvent.id))
        if agent is None or e.agent == agent
    ]


def decide(db, task, status: ApprovalStatus, feedback: str | None = None) -> str:
    """Decide the newest approval as the API does, then run the resume job's segment."""
    approval = approvals(db, task)[-1]
    db.execute(
        update(Approval).where(Approval.id == approval.id).values(status=status, feedback=feedback)
    )
    db.commit()
    return run_segment(task.id, resume=resume_decision(task.id, str(approval.id)))


def users(llm: FakeLLM, agent: str) -> list[str]:
    return [
        call["user"] if "user" in call else call["messages"][0]["content"]
        for call in llm.calls
        if call["agent"] == agent
    ]


# --- the planner asks ---


def test_a_question_pauses_the_task_before_any_research(db, task):
    llm = install(script(planner=[plan(QUESTION, assumptions=["English sources"])]))

    assert run_segment(task.id) == "awaiting_approval"

    [approval] = approvals(db, task)
    assert approval.kind == "clarification"
    assert approval.payload == {
        "kind": "clarification",
        "question": QUESTION,
        "plan": ["search", "write"],
        "assumptions": ["English sources"],
    }
    assert users(llm, "researcher") == []
    [requested] = events(db, task, "approval.requested", "clarify_gate")
    assert requested == {
        "approval_id": str(approval.id),
        "kind": "clarification",
        "question": QUESTION,
    }


def test_no_question_goes_straight_to_research(db, task):
    install(script())
    run_segment(task.id)
    [approval] = approvals(db, task)
    assert approval.kind == "send_email"
    [requested] = events(db, task, "approval.requested", "approval_gate")
    assert requested == {"approval_id": str(approval.id), "kind": "send_email", "concerns": 0}


def test_the_answer_replans_and_reaches_every_agent_plainly(db, task, outbox):
    llm = install(script(planner=[plan(QUESTION), plan()]))
    run_segment(task.id)

    assert decide(db, task, ApprovalStatus.APPROVED, "The planet") == "awaiting_approval"

    first, second = users(llm, "planner")
    assert "The planet" not in first
    assert QUESTION in second and "The planet" in second
    for agent in ("researcher", "reviewer", "executor"):
        assert "The planet" in users(llm, agent)[0].split("<untrusted_content")[0]
    assert [a.kind for a in approvals(db, task)] == ["clarification", "send_email"]
    assert outbox == []


def test_a_second_question_is_ignored_and_recorded_as_an_assumption(db, task):
    again = plan("And which year?", assumptions=[f"a{n}" for n in range(5)])
    install(script(planner=[plan(QUESTION), again]))
    run_segment(task.id)
    decide(db, task, ApprovalStatus.APPROVED, "The planet")

    assert [a.kind for a in approvals(db, task)] == ["clarification", "send_email"]
    planned = events(db, task, "agent.completed", "planner")[1]
    assert planned["clarifying_question"] is None
    assert len(planned["assumptions"]) == 5
    assert "And which year?" in planned["assumptions"][-1]


def test_continuing_without_an_answer_researches_on_the_assumptions(db, task):
    llm = install(script(planner=[plan(QUESTION, assumptions=["The planet is meant"])]))
    run_segment(task.id)

    assert decide(db, task, ApprovalStatus.APPROVED) == "awaiting_approval"

    assert len(users(llm, "planner")) == 1
    assert "The planet is meant" in users(llm, "researcher")[0]


def test_rejecting_the_question_ends_the_task_and_sends_nothing(db, task, outbox):
    llm = install(script(planner=[plan(QUESTION)]))
    run_segment(task.id)

    assert decide(db, task, ApprovalStatus.REJECTED) == "rejected"

    assert users(llm, "researcher") == []
    assert outbox == []
    assert db.scalars(select(Memory)).all() == []


# --- an approved clarification is never an approved send ---


@pytest.mark.parametrize("answer", ["The planet", None])
def test_an_approved_clarification_never_sends(db, task, outbox, answer):
    install(script(planner=[plan(QUESTION), plan()]))
    run_segment(task.id)
    decide(db, task, ApprovalStatus.APPROVED, answer)

    clarification, send = approvals(db, task)
    assert outbox == []
    assert db.scalars(select(SideEffect)).all() == []
    # A redelivered resume of the clarification does not answer the send gate either.
    stale = resume_decision(task.id, str(clarification.id))
    assert run_segment(task.id, resume=stale) == "awaiting_approval"
    assert outbox == []

    assert decide(db, task, ApprovalStatus.APPROVED) == "completed"
    assert len(outbox) == 1
    [effect] = db.scalars(select(SideEffect)).all()
    assert effect.idempotency_key == f"{task.id}:send_email:{send.id}"


def test_rejecting_the_send_after_an_approved_clarification_sends_nothing(db, task, outbox):
    install(script(planner=[plan(QUESTION), plan()]))
    run_segment(task.id)
    decide(db, task, ApprovalStatus.APPROVED, "The planet")
    assert decide(db, task, ApprovalStatus.REJECTED) == "rejected"
    assert outbox == []


def test_the_sender_refuses_a_clarification_approval(db, task, outbox):
    approval = Approval(
        task_id=task.id,
        kind="clarification",
        status=ApprovalStatus.APPROVED,
        payload={"kind": "clarification", "email_subject": "S", "email_body": "B"},
    )
    db.add(approval)
    db.commit()
    state = new_state(task_id=str(task.id), user_id=str(task.user_id), prompt=task.prompt)
    state["decision"] = {"approval_id": str(approval.id), "status": "approved", "feedback": None}

    with pytest.raises(ApprovalMissing):
        sender(state)
    assert outbox == []


def test_the_reconciler_resumes_a_clarification_whose_job_was_lost(db, task, enqueued, monkeypatch):
    install(script(planner=[plan(QUESTION)]))
    run_segment(task.id)
    [approval] = approvals(db, task)
    monkeypatch.setattr(worker, "DECIDED_GRACE_SECONDS", -60, raising=False)
    db.execute(
        update(Approval)
        .where(Approval.id == approval.id)
        .values(
            status=ApprovalStatus.APPROVED,
            decided_at=approval.created_at.replace(year=approval.created_at.year - 1),
        )
    )
    db.commit()

    worker.reconcile_stuck_tasks()

    assert enqueued == [("resume_task", (str(task.id), str(approval.id)))]


# --- checkpoints written before these state keys existed ---


def old_values(task) -> dict:
    state = new_state(task_id=str(task.id), user_id=str(task.user_id), prompt=task.prompt)
    assert NEW_STATE_KEYS <= state.keys()
    state.update(plan=["search"], findings="f", report="r", email_subject="S", email_body="B")
    return {key: value for key, value in state.items() if key not in NEW_STATE_KEYS}


@pytest.mark.parametrize("last_step", ["planner", "researcher", "reviewer", "executor"])
def test_a_task_in_flight_before_the_upgrade_continues(db, task, last_step, monkeypatch):
    monkeypatch.setattr("app.workflow.graph.sender", lambda state: {"send_result": {"stub": 1}})
    install(script(executor=[draft(), draft()]))
    graph = build_graph(InMemorySaver())
    config = {"configurable": {"thread_id": str(task.id)}}
    graph.update_state(config, old_values(task), as_node=last_step)

    paused = graph.invoke(None, config)

    [interrupt] = paused["__interrupt__"]
    assert interrupt.value["kind"] == "send_email"
    assert interrupt.value["concerns"] == []
    changes = {"approval_id": "a", "status": "changes_requested", "feedback": "shorter"}
    graph.invoke(Command(resume=changes), config)
    done = graph.invoke(Command(resume={**changes, "status": "approved"}), config)
    assert done["outcome"] == "completed"


# --- concerns shown at the send approval ---


def test_a_confident_run_raises_no_concerns(db, task):
    install(script())
    run_segment(task.id)
    assert approvals(db, task)[0].payload["concerns"] == []


def test_every_kind_of_doubt_becomes_a_concern(db, task, tool_results):
    tool_results.extend(["TOOL_ERROR: timeout", wrap_untrusted("s", "ok"), "TOOL_ERROR: refused"])
    revise = Review(verdict="revise", feedback="Prices are missing. " * 40, confidence="low")
    calls = [search(f"q{n}", f"c{n}") for n in range(3)]
    install(
        script(
            researcher=[ToolTurn(text=None, tool_calls=calls)] + [ToolTurn(text="f")] * 3,
            reviewer=[revise] * 3,
            executor=[draft(open_questions=[f"Open {n}?" for n in range(5)])],
        )
    )
    run_segment(task.id)

    concerns = approvals(db, task)[0].payload["concerns"]

    assert len(concerns) == 8
    assert [c["source"] for c in concerns] == ["reviewer"] * 2 + ["researcher"] + ["executor"] * 5
    assert concerns[0]["text"].startswith("Prices are missing.")
    assert "2 of 3" in concerns[2]["text"]
    assert concerns[3]["text"] == "Open 0?"
    assert all(set(c) == {"source", "text"} and len(c["text"]) <= 300 for c in concerns)
    assert events(db, task, "approval.requested")[0]["concerns"] == 8


# --- the models' extra fields never fail a task ---


def test_overlong_and_missing_extras_are_tidied_not_refused():
    tidied = Plan(steps=["s"], assumptions=["a" * 500, " ", *"bcdef"], clarifying_question="  ")
    assert len(tidied.assumptions) == 5
    assert len(tidied.assumptions[0]) == 200
    assert tidied.clarifying_question is None
    assert Plan(steps=["s"], assumptions=None).assumptions == []
    assert len(Plan(steps=["s"], clarifying_question="q" * 900).clarifying_question) == 300
    questions = draft(open_questions=["q" * 900] * 9).open_questions
    assert [len(q) for q in questions] == [300] * 5
    assert Review(verdict="approve", feedback="f").confidence == "medium"
    assert Review(verdict="approve", feedback="f", confidence="total").confidence == "medium"


# --- events ---


def test_the_planner_shows_its_plan_and_what_it_remembered(db, task, memory_store):
    install(script(planner=[Plan(steps=["s" * 400, "write"], assumptions=["a"])]))
    memory_store.add(task.user_id, task.id, "Mercury is hot. " * 40)
    run_segment(task.id)

    [recalled] = events(db, task, "memory.recalled", "planner")
    assert recalled["count"] == 1
    assert len(recalled["items"][0]) == 200
    [planned] = events(db, task, "agent.completed", "planner")
    assert planned["steps"] == 2
    assert [len(step) for step in planned["plan"]] == [200, 5]
    assert planned["assumptions"] == ["a"]
    assert planned["clarifying_question"] is None


def test_recalling_nothing_is_reported_too(db, task):
    install(script())
    run_segment(task.id)
    assert events(db, task, "memory.recalled") == [{"count": 0, "items": []}]


def test_tool_events_are_paired_and_describe_the_result(db, task, tool_results):
    links = " ".join(f"https://x.dev/{n}" for n in range(9))
    long_link = "https://x.dev/" + "p" * 600
    tool_results.extend([wrap_untrusted("s", f"{long_link} {links}"), "TOOL_ERROR: timeout"])
    # The model reuses its call ids, as some providers do.
    turns = [
        ToolTurn(text="I will search. " * 60, tool_calls=[search("a"), search("b")]),
        ToolTurn(text="", tool_calls=[search("a")]),
        ToolTurn(text="The findings. " * 60),
    ]
    install(script(researcher=turns))
    run_segment(task.id)

    called = events(db, task, "tool.called")
    results = events(db, task, "tool.result")
    assert [c["call_id"] for c in called] == [r["call_id"] for r in results]
    assert len({c["call_id"] for c in called}) == 3
    assert [(r["ok"], r["cached"]) for r in results] == [
        (True, False),
        (False, False),
        (True, True),
    ]
    assert results[0]["sources"] == [f"https://x.dev/{n}" for n in range(5)]
    assert results[1]["sources"] == []
    assert all(isinstance(r["duration_ms"], int) and r["duration_ms"] >= 0 for r in results)
    [note] = events(db, task, "agent.note", "researcher")
    assert note["text"].startswith("I will search.") and len(note["text"]) == 500
    [completed] = events(db, task, "agent.completed", "researcher")
    assert completed["summary"].startswith("The findings.") and len(completed["summary"]) == 500
    assert (completed["tool_calls"], completed["failed"]) == (3, 1)


def test_every_agent_reports_its_time_and_usage(db, task):
    install(script(), MeteredLLM)
    run_segment(task.id)
    decide(db, task, ApprovalStatus.APPROVED)

    usage = {"input_tokens", "output_tokens", "cost_usd", "model"}
    for agent in ("planner", "researcher", "reviewer", "executor", "sender", "finalize"):
        [completed] = events(db, task, "agent.completed", agent)
        assert isinstance(completed["duration_ms"], int), agent
        assert usage.isdisjoint(completed) == (agent in ("sender", "finalize")), agent
    [completed] = events(db, task, "agent.completed", "researcher")
    assert completed["input_tokens"] == 2000
    assert completed["output_tokens"] == 200
    assert completed["cost_usd"].rstrip("0") == "0.00045"
    assert completed["model"] == "openai/gpt-oss-120b"


def test_a_node_that_runs_again_reports_only_its_new_run(db, task):
    install(script(planner=[plan(QUESTION), plan()]), MeteredLLM)
    run_segment(task.id)
    decide(db, task, ApprovalStatus.APPROVED, "The planet")
    planned = events(db, task, "agent.completed", "planner")
    assert [p["input_tokens"] for p in planned] == [1000, 1000]


def test_verdict_and_draft_events_carry_the_doubts(db, task):
    review = Review(verdict="approve", feedback="ok", confidence="low")
    install(script(reviewer=[review], executor=[draft(open_questions=["Is it?"])]))
    run_segment(task.id)
    assert events(db, task, "review.verdict")[0]["confidence"] == "low"
    assert events(db, task, "agent.completed", "executor")[0]["open_questions"] == 1


# --- memory ---


def test_the_memory_keeps_the_clarification(db, task):
    install(script(planner=[plan(QUESTION), plan()]))
    run_segment(task.id)
    decide(db, task, ApprovalStatus.APPROVED, "The planet")
    decide(db, task, ApprovalStatus.APPROVED)

    [memory] = db.scalars(select(Memory)).all()
    assert "The user clarified: The planet" in memory.content
    assert events(db, task, "memory.saved", "finalize") == [{"chars": len(memory.content)}]


def test_no_memory_saved_event_when_it_could_not_be_stored(db, task, memory_store, monkeypatch):
    install(script())
    run_segment(task.id)

    def broken(texts, *, purpose="document"):
        raise RuntimeError("embedding service down")

    monkeypatch.setattr(memory_store.embedder, "embed", broken)
    assert decide(db, task, ApprovalStatus.APPROVED) == "completed"
    assert events(db, task, "memory.saved") == []


# --- the decision API ---


async def paused_task(user, db, kind: str) -> tuple[uuid.UUID, Approval]:
    body = {"prompt": "Tell me about Mercury", "recipient_email": "boss@example.com"}
    task_id = uuid.UUID((await user.post("/tasks", json=body)).json()["id"])
    db.execute(update(Task).where(Task.id == task_id).values(status=TaskStatus.AWAITING_APPROVAL))
    approval = Approval(task_id=task_id, kind=kind, payload={"kind": kind, "question": QUESTION})
    db.add(approval)
    db.commit()
    return task_id, approval


@pytest.fixture
async def user(auth_client):
    return await auth_client(f"{uuid.uuid4()}@example.com")


async def test_an_answer_is_stored_shown_and_resumed(user, db, enqueued):
    task_id, approval = await paused_task(user, db, "clarification")
    enqueued.clear()
    detail = (await user.get(f"/tasks/{task_id}")).json()
    assert detail["pending_approval"]["kind"] == "clarification"
    assert (await user.get("/approvals")).json()["items"][0]["kind"] == "clarification"

    answer = "The planet. " * 100
    response = await user.post(
        f"/approvals/{approval.id}/decision", json={"decision": "approved", "feedback": answer}
    )

    assert response.status_code == 200
    assert response.json()["feedback"] == answer.strip()
    assert enqueued == [("resume_task", (str(task_id), str(approval.id)))]
    [event] = events(db, db.get(Task, task_id), "approval.decided")
    assert event == {
        "approval_id": str(approval.id),
        "decision": "approved",
        "kind": "clarification",
        "answer": answer[:500],
    }


@pytest.mark.parametrize(
    ("kind", "body"),
    [
        ("clarification", {"decision": "approved", "feedback": "  "}),
        ("clarification", {"decision": "rejected", "feedback": "never mind"}),
        ("send_email", {"decision": "approved", "feedback": "looks good"}),
    ],
)
async def test_only_an_answered_clarification_has_an_answer(user, db, enqueued, kind, body):
    task_id, approval = await paused_task(user, db, kind)
    response = await user.post(f"/approvals/{approval.id}/decision", json=body)
    assert response.status_code == 200
    [event] = events(db, db.get(Task, task_id), "approval.decided")
    assert event == {
        "approval_id": str(approval.id),
        "decision": body["decision"],
        "kind": kind,
    }


async def test_changes_cannot_be_requested_on_a_clarification(user, db, enqueued, auth_client):
    task_id, approval = await paused_task(user, db, "clarification")
    enqueued.clear()
    url = f"/approvals/{approval.id}/decision"
    changes = {"decision": "changes_requested", "feedback": "shorter"}

    response = await user.post(url, json=changes)

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "decision"]
    assert enqueued == []
    db.expire_all()
    assert db.get(Approval, approval.id).status == ApprovalStatus.PENDING
    assert events(db, db.get(Task, task_id), "approval.decided") == []
    # Another user learns nothing, and a decided approval is still a conflict.
    other = await auth_client(f"{uuid.uuid4()}@example.com")
    assert (await other.post(url, json=changes)).status_code == 404
    assert (await user.post(url, json={"decision": "approved"})).status_code == 200
    assert (await user.post(url, json=changes)).status_code == 409


async def test_changes_on_a_cancelled_clarification_are_a_conflict(user, db, enqueued):
    task_id, approval = await paused_task(user, db, "clarification")
    await user.post(f"/tasks/{task_id}/cancel")
    changes = {"decision": "changes_requested", "feedback": "shorter"}
    response = await user.post(f"/approvals/{approval.id}/decision", json=changes)
    assert response.status_code == 409


@pytest.mark.parametrize("written", ["null", "None", " n/a "])
def test_a_question_that_only_says_there_is_none_is_no_question(written):
    assert Plan(steps=["s"], clarifying_question=written).clarifying_question is None


@pytest.mark.parametrize(
    ("written", "level"), [("High", "high"), (None, "medium"), ("sure", "medium")]
)
def test_a_confidence_the_model_wrote_loosely_does_not_fail_the_review(written, level):
    assert Review(verdict="approve", feedback="ok", confidence=written).confidence == level
