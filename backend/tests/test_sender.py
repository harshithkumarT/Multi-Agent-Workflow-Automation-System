import smtplib
import ssl
import threading
import time
import uuid

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from pydantic import SecretStr
from sqlalchemy import select

from app import mailer
from app.db import sync_session
from app.llm import FakeLLM, ToolCall, ToolTurn, set_llm_for_tests
from app.mailer import MailError, MailRejected, send_email, set_mailer_for_tests
from app.memory import HashEmbedder, PgVectorMemoryStore, set_memory_store_for_tests
from app.models import (
    Approval,
    ApprovalStatus,
    SideEffect,
    SideEffectStatus,
    Task,
    TaskEvent,
    User,
)
from app.tools.sanitize import wrap_untrusted
from app.workflow import nodes
from app.workflow.graph import build_graph
from app.workflow.nodes import Draft, Plan, Review
from app.workflow.sender import ApprovalMissing, TaskCancelled, run_side_effect, sender
from app.workflow.state import new_state

DRAFT = {
    "kind": "send_email",
    "email_subject": "Agent frameworks",
    "email_body": "Here is the comparison.",
    "report": "# Report",
}


@pytest.fixture
def task(db) -> Task:
    user = User(email=f"{uuid.uuid4()}@example.com", password_hash="x")
    db.add(user)
    db.flush()
    task = Task(
        user_id=user.id, prompt="Compare agent frameworks", recipient_email="boss@example.com"
    )
    db.add(task)
    db.commit()
    return task


def add_approval(db, task, status=ApprovalStatus.APPROVED, payload=DRAFT) -> Approval:
    approval = Approval(task_id=task.id, payload=payload, status=status)
    db.add(approval)
    db.commit()
    return approval


@pytest.fixture
def sent():
    """Captures every email instead of sending it."""
    outbox: list[dict] = []

    def capture(**message):
        outbox.append(message)

    set_mailer_for_tests(capture)
    yield outbox
    set_mailer_for_tests(None)


def state_for(task, approval_id, status="approved") -> dict:
    state = new_state(task_id=str(task.id), user_id=str(task.user_id), prompt=task.prompt)
    state.update(
        email_subject=DRAFT["email_subject"],
        email_body=DRAFT["email_body"],
        report=DRAFT["report"],
        decision={"approval_id": str(approval_id), "status": status, "feedback": None},
    )
    return state


def side_effects(db, task) -> list[SideEffect]:
    db.expire_all()
    return list(db.scalars(select(SideEffect).where(SideEffect.task_id == task.id)))


# run_side_effect


def test_same_key_runs_the_action_once_and_returns_the_stored_result(db, task):
    calls = []

    def action():
        calls.append(1)
        return {"sent": True}

    first = run_side_effect(db, task_id=task.id, key="k1", kind="send_email", action=action)
    second = run_side_effect(db, task_id=task.id, key="k1", kind="send_email", action=action)

    assert first == second == {"sent": True}
    assert len(calls) == 1
    [row] = side_effects(db, task)
    assert row.status == SideEffectStatus.DONE
    assert row.completed_at is not None
    db.expire_all()
    done = db.scalars(
        select(TaskEvent).where(TaskEvent.task_id == task.id, TaskEvent.type == "side_effect.done")
    ).all()
    assert len(done) == 1
    assert done[0].payload["key"] == "k1"


def test_failed_action_is_recorded_and_a_retry_runs_it_again(db, task):
    def broken():
        raise MailError("SMTP server unavailable")

    with pytest.raises(MailError, match="SMTP server unavailable"):
        run_side_effect(db, task_id=task.id, key="k2", kind="send_email", action=broken)

    [row] = side_effects(db, task)
    assert row.status == SideEffectStatus.FAILED
    assert "SMTP server unavailable" in row.result["error"]

    # The session is usable and the row is not left locked.
    result = run_side_effect(
        db, task_id=task.id, key="k2", kind="send_email", action=lambda: {"sent": True}
    )
    assert result == {"sent": True}
    [row] = side_effects(db, task)
    assert row.status == SideEffectStatus.DONE
    assert row.result == {"sent": True}


def test_failed_action_does_not_hold_the_row_lock(db, task):
    def broken():
        raise MailError("down")

    with pytest.raises(MailError):
        run_side_effect(db, task_id=task.id, key="k3", kind="send_email", action=broken)

    with sync_session() as other:
        row = other.scalar(
            select(SideEffect)
            .where(SideEffect.idempotency_key == "k3")
            .with_for_update(nowait=True)
        )
        assert row.status == SideEffectStatus.FAILED
        other.rollback()


def test_concurrent_callers_run_the_action_once(db, task):
    calls = []
    results = []
    errors = []
    start = threading.Barrier(2)

    def action():
        calls.append(1)
        time.sleep(0.3)
        return {"sent": True}

    def call():
        try:
            start.wait()
            with sync_session() as session:
                results.append(
                    run_side_effect(
                        session, task_id=task.id, key="k4", kind="send_email", action=action
                    )
                )
        except Exception as error:  # surfaced below
            errors.append(error)

    threads = [threading.Thread(target=call) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert errors == []
    assert len(calls) == 1
    assert results == [{"sent": True}, {"sent": True}]


# sender


def test_sender_sends_once_to_the_task_recipient_with_the_key_as_message_id(db, task, sent):
    approval = add_approval(db, task)
    key = f"{task.id}:send_email:{approval.id}"
    # RFC 5322 forbids ":" in a Message-ID's left part, so the key's colons become dots.
    message_id = f"<{task.id}.send_email.{approval.id}@agentflow>"

    result = sender(state_for(task, approval.id))
    again = sender(state_for(task, approval.id))

    assert sent == [
        {
            "to": "boss@example.com",
            "subject": "Agent frameworks",
            "body": "Here is the comparison.",
            "message_id": message_id,
        }
    ]
    # The address stays out of graph state (and so out of checkpoints).
    assert result == again == {"send_result": {"message_id": message_id}}
    [row] = side_effects(db, task)
    assert row.idempotency_key == key
    assert row.kind == "send_email"
    assert row.result == {"to": "boss@example.com", "message_id": message_id}


def test_sender_sends_the_draft_the_human_approved(db, task, sent):
    approval = add_approval(db, task, payload={**DRAFT, "email_subject": "Approved subject"})
    state = state_for(task, approval.id)
    state["email_subject"] = "Something else"

    sender(state)

    assert sent[0]["subject"] == "Approved subject"


def test_sender_refuses_a_rejected_decision(db, task, sent):
    approval = add_approval(db, task, status=ApprovalStatus.REJECTED)

    with pytest.raises(AssertionError):
        sender(state_for(task, approval.id, status="rejected"))

    assert sent == []
    assert side_effects(db, task) == []


@pytest.mark.parametrize("approval_status", [ApprovalStatus.PENDING, ApprovalStatus.REJECTED])
def test_sender_needs_an_approved_approval_row(db, task, sent, approval_status):
    approval = add_approval(db, task, status=approval_status)

    with pytest.raises(ApprovalMissing):
        sender(state_for(task, approval.id))

    assert sent == []
    assert side_effects(db, task) == []


def test_sender_rejects_an_approval_of_another_task(db, task, sent):
    other_task = Task(user_id=task.user_id, prompt="other", recipient_email="x@example.com")
    db.add(other_task)
    db.commit()
    approval = add_approval(db, other_task)

    with pytest.raises(ApprovalMissing):
        sender(state_for(task, approval.id))
    with pytest.raises(ApprovalMissing):
        sender(state_for(task, uuid.uuid4()))
    with pytest.raises(ApprovalMissing):
        sender(state_for(task, "not-a-uuid"))

    assert sent == []


def test_smtp_failure_marks_failed_and_a_retry_sends_exactly_one(db, task, sent):
    approval = add_approval(db, task)
    attempts = []

    def flaky(**message):
        attempts.append(message)
        if len(attempts) == 1:
            raise MailError("connection refused")
        sent.append(message)

    set_mailer_for_tests(flaky)
    with pytest.raises(MailError):
        sender(state_for(task, approval.id))
    [row] = side_effects(db, task)
    assert row.status == SideEffectStatus.FAILED

    sender(state_for(task, approval.id))
    sender(state_for(task, approval.id))

    assert len(sent) == 1
    [row] = side_effects(db, task)
    assert row.status == SideEffectStatus.DONE


@pytest.fixture
def paused_graph(db, task, monkeypatch):
    """A graph for `task` paused at the approval gate, and an approved decision for it."""
    set_memory_store_for_tests(PgVectorMemoryStore(HashEmbedder()))
    monkeypatch.setattr(
        nodes, "run_tool", lambda name, arguments: wrap_untrusted("q", "LangGraph https://x.dev")
    )
    search = ToolCall(id="c1", name="web_search", arguments={"query": "agents"})
    set_llm_for_tests(
        FakeLLM(
            {
                "planner": [Plan(steps=["search"])],
                "researcher": [ToolTurn(text=None, tool_calls=[search]), ToolTurn(text="found")],
                "reviewer": [Review(verdict="approve", feedback="ok")],
                "executor": [
                    Draft(**{k: DRAFT[k] for k in ("report", "email_subject", "email_body")})
                ],
            }
        )
    )
    graph = build_graph(InMemorySaver())
    config = {"configurable": {"thread_id": str(task.id)}}
    graph.invoke(
        new_state(task_id=str(task.id), user_id=str(task.user_id), prompt=task.prompt), config
    )
    approval = add_approval(db, task)
    decision = {"approval_id": str(approval.id), "status": "approved", "feedback": None}
    yield graph, config, decision
    set_llm_for_tests(None)
    set_memory_store_for_tests(None)


def test_graph_sends_once_when_the_sender_replays(paused_graph, sent):
    graph, config, decision = paused_graph

    graph.invoke(Command(resume=decision), config)
    # A redelivered resume job replays the sender from the last checkpoint.
    graph.update_state(config, {"send_result": None}, as_node="approval_gate")
    graph.invoke(None, config)

    assert len(sent) == 1
    assert sent[0]["to"] == "boss@example.com"
    assert graph.get_state(config).values["outcome"] == "completed"


def test_graph_sends_once_when_the_same_decision_resumes_twice(paused_graph, sent):
    graph, config, decision = paused_graph

    graph.invoke(Command(resume=decision), config)
    graph.invoke(Command(resume=decision), config)

    assert len(sent) == 1
    assert graph.get_state(config).values["outcome"] == "completed"


def test_recipient_never_enters_graph_state(paused_graph, sent):
    graph, config, decision = paused_graph

    graph.invoke(Command(resume=decision), config)

    assert sent[0]["to"] == "boss@example.com"
    for snapshot in graph.get_state_history(config):
        assert "boss@example.com" not in repr(snapshot.values)


# mailer


class FakeSMTP:
    instances: list["FakeSMTP"] = []

    def __init__(self, host, port, timeout):
        self.host, self.port, self.timeout = host, port, timeout
        self.messages = []
        # The protocol steps in order: ("starttls", context), ("login", user, password),
        # ("send",), ("quit",), ("close",).
        self.steps = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        # Like smtplib.SMTP: leaving the block sends QUIT.
        self.quit()
        return False

    def starttls(self, *, context=None):
        self.steps.append(("starttls", context))

    def login(self, user, password):
        self.steps.append(("login", user, password))

    def send_message(self, message):
        self.steps.append(("send",))
        self.messages.append(message)

    def quit(self):
        self.steps.append(("quit",))

    def close(self):
        self.steps.append(("close",))


class QuitFailsSMTP(FakeSMTP):
    """Accepts the message, then answers QUIT with an error."""

    def quit(self):
        raise smtplib.SMTPResponseException(451, b"closing badly")


def test_send_email_ignores_a_failed_quit_after_the_message_was_accepted(monkeypatch, caplog):
    FakeSMTP.instances = []
    monkeypatch.setattr(smtplib, "SMTP", QuitFailsSMTP)

    send_email(to="boss@example.com", subject="s", body="b", message_id="<k@agentflow>")

    [smtp] = FakeSMTP.instances
    assert len(smtp.messages) == 1
    assert "QUIT" in caplog.text


def test_failed_quit_still_records_the_send_as_done(db, task, monkeypatch):
    FakeSMTP.instances = []
    monkeypatch.setattr(smtplib, "SMTP", QuitFailsSMTP)
    approval = add_approval(db, task)

    sender(state_for(task, approval.id))
    sender(state_for(task, approval.id))

    assert sum(len(smtp.messages) for smtp in FakeSMTP.instances) == 1
    [row] = side_effects(db, task)
    assert row.status == SideEffectStatus.DONE


def test_send_email_raises_mail_rejected_when_the_message_is_refused(monkeypatch):
    class RefusingSMTP(FakeSMTP):
        def send_message(self, message):
            raise smtplib.SMTPDataError(554, b"rejected")

    monkeypatch.setattr(smtplib, "SMTP", RefusingSMTP)

    with pytest.raises(MailRejected, match="rejected"):
        send_email(to="boss@example.com", subject="s", body="b", message_id="<k@agentflow>")


def test_send_email_uses_smtp_with_a_timeout_and_the_message_id(monkeypatch, settings):
    FakeSMTP.instances = []
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)

    send_email(
        to="boss@example.com",
        subject="Line one\r\nBcc: attacker@evil.com",
        body="Hello",
        message_id="<k@agentflow>",
    )

    [smtp] = FakeSMTP.instances
    assert (smtp.host, smtp.port, smtp.timeout) == (settings.smtp_host, settings.smtp_port, 20)
    [message] = smtp.messages
    assert message["To"] == "boss@example.com"
    assert message["From"] == settings.smtp_from
    assert message["Message-ID"] == "<k@agentflow>"
    assert message["Bcc"] is None
    assert message["Subject"] == "Line one Bcc: attacker@evil.com"
    assert message.get_content().strip() == "Hello"


def test_send_email_raises_mail_error_when_smtp_is_unreachable(monkeypatch, settings):
    monkeypatch.setattr(settings, "smtp_host", "127.0.0.1")
    monkeypatch.setattr(settings, "smtp_port", 1)

    with pytest.raises(MailError):
        send_email(to="boss@example.com", subject="s", body="b", message_id="<k@agentflow>")


def test_send_email_delivers_through_the_dev_smtp_server(settings):
    subject = f"agentflow test {uuid.uuid4()}"
    message_id = f"<{uuid.uuid4()}@agentflow>"

    send_email(to="boss@example.com", subject=subject, body="b", message_id=message_id)

    response = httpx.get(
        f"http://{settings.smtp_host}:8025/api/v1/search", params={"query": f'subject:"{subject}"'}
    )
    response.raise_for_status()
    [message] = response.json()["messages"]
    assert message["MessageID"] == message_id.strip("<>")
    assert [to["Address"] for to in message["To"]] == ["boss@example.com"]


def test_mailer_override_is_used_and_reset():
    captured = []
    set_mailer_for_tests(lambda **message: captured.append(message))
    try:
        mailer.send_email(to="a@example.com", subject="s", body="b", message_id="<m@agentflow>")
    finally:
        set_mailer_for_tests(None)
    assert captured == [
        {"to": "a@example.com", "subject": "s", "body": "b", "message_id": "<m@agentflow>"}
    ]


def test_a_side_effect_of_a_cancelled_task_does_not_run(db, task):
    from sqlalchemy import update

    from app.models import TaskStatus

    db.execute(update(Task).where(Task.id == task.id).values(status=TaskStatus.CANCELLED))
    db.commit()
    calls = []

    with pytest.raises(TaskCancelled):
        run_side_effect(
            db, task_id=task.id, key="k-cancel", kind="send_email", action=lambda: calls.append(1)
        )

    assert calls == []
    [row] = side_effects(db, task)
    assert row.status == SideEffectStatus.PENDING  # never done, so it can never be skipped past


def test_plain_smtp_neither_upgrades_nor_logs_in(monkeypatch):
    FakeSMTP.instances = []
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)

    send_email(to="boss@example.com", subject="s", body="b", message_id="<k@agentflow>")

    [smtp] = FakeSMTP.instances
    assert smtp.steps == [("send",), ("quit",)]


def test_starttls_upgrades_with_a_verifying_context_then_logs_in_before_sending(
    monkeypatch, settings
):
    FakeSMTP.instances = []
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(settings, "smtp_starttls", True)
    monkeypatch.setattr(settings, "smtp_username", "mailer@example.com")
    monkeypatch.setattr(settings, "smtp_password", SecretStr("smtp-password"))

    send_email(to="boss@example.com", subject="s", body="b", message_id="<k@agentflow>")

    [smtp] = FakeSMTP.instances
    [name, context] = smtp.steps[0]
    assert name == "starttls"
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert smtp.steps[1:] == [
        ("login", "mailer@example.com", "smtp-password"),
        ("send",),
        ("quit",),
    ]


def test_login_without_starttls_when_only_a_username_is_set(monkeypatch, settings):
    FakeSMTP.instances = []
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(settings, "smtp_username", "mailer@example.com")
    monkeypatch.setattr(settings, "smtp_password", SecretStr("smtp-password"))

    send_email(to="boss@example.com", subject="s", body="b", message_id="<k@agentflow>")

    [smtp] = FakeSMTP.instances
    assert smtp.steps == [
        ("login", "mailer@example.com", "smtp-password"),
        ("send",),
        ("quit",),
    ]


@pytest.mark.parametrize(
    "step, error, raised",
    [
        ("starttls", smtplib.SMTPNotSupportedError("STARTTLS not supported"), MailError),
        ("starttls", ssl.SSLCertVerificationError("certificate verify failed"), MailError),
        # Wrong credentials stay wrong: a permanent (5xx) refusal is not retried.
        ("login", smtplib.SMTPAuthenticationError(535, b"bad credentials"), MailRejected),
    ],
)
def test_a_failed_upgrade_or_login_is_a_mail_error_and_sends_nothing(
    monkeypatch, settings, step, error, raised
):
    class FailingSMTP(FakeSMTP):
        pass

    def fail(self, *args, **kwargs):
        self.steps.append((step,))
        raise error

    setattr(FailingSMTP, step, fail)
    FakeSMTP.instances = []
    monkeypatch.setattr(smtplib, "SMTP", FailingSMTP)
    monkeypatch.setattr(settings, "smtp_starttls", True)
    monkeypatch.setattr(settings, "smtp_username", "mailer@example.com")
    monkeypatch.setattr(settings, "smtp_password", SecretStr("smtp-password"))

    with pytest.raises(raised):
        send_email(to="boss@example.com", subject="s", body="b", message_id="<k@agentflow>")

    [smtp] = FakeSMTP.instances
    assert smtp.messages == []
    assert smtp.steps[-1] == ("close",)


@pytest.mark.parametrize(
    "error, raised",
    [
        (smtplib.SMTPDataError(451, b"try again later"), MailError),
        (smtplib.SMTPDataError(552, b"message too big"), MailRejected),
        (
            smtplib.SMTPSenderRefused(553, b"sender not allowed", "agentflow@localhost"),
            MailRejected,
        ),
        (smtplib.SMTPSenderRefused(421, b"too busy", "agentflow@localhost"), MailError),
        (smtplib.SMTPRecipientsRefused({"boss@example.com": (550, b"no such user")}), MailRejected),
        (smtplib.SMTPRecipientsRefused({"boss@example.com": (450, b"mailbox busy")}), MailError),
        (smtplib.SMTPServerDisconnected("gone"), MailError),
    ],
)
def test_permanent_refusals_are_mail_rejected_and_temporary_ones_mail_error(
    monkeypatch, error, raised
):
    class RefusingSMTP(FakeSMTP):
        def send_message(self, message):
            raise error

    monkeypatch.setattr(smtplib, "SMTP", RefusingSMTP)

    with pytest.raises(raised) as caught:
        send_email(to="boss@example.com", subject="s", body="b", message_id="<k@agentflow>")

    assert type(caught.value) is raised  # MailRejected is not a (retryable) MailError


def test_logging_in_without_starttls_is_warned_about(monkeypatch, settings, caplog):
    FakeSMTP.instances = []
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(settings, "smtp_username", "mailer@example.com")
    monkeypatch.setattr(settings, "smtp_password", SecretStr("smtp-password"))

    send_email(to="boss@example.com", subject="s", body="b", message_id="<k@agentflow>")

    assert "without STARTTLS" in caplog.text
    assert "smtp-password" not in caplog.text


def test_a_permanently_refused_email_fails_the_task_without_a_retry(db, task):
    approval = add_approval(db, task)

    def refuse(**message):
        raise MailRejected("could not send email: SMTPRecipientsRefused: 550 no such user")

    set_mailer_for_tests(refuse)
    try:
        from app.workflow import runner

        assert not isinstance(MailRejected("x"), runner.RETRYABLE_ERRORS)
        assert isinstance(MailRejected("x"), runner.DETERMINISTIC_ERRORS)
        assert (
            runner.user_error_message(MailRejected("550 no such user"))
            == (runner.USER_ERROR_MESSAGES["MailRejected"])
        )
        with pytest.raises(MailRejected):
            sender(state_for(task, approval.id))
    finally:
        set_mailer_for_tests(None)
    [row] = side_effects(db, task)
    assert row.status == SideEffectStatus.FAILED
