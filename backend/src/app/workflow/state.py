"""The state the workflow graph checkpoints between steps.

It never holds the email recipient: the sender reads that from `tasks.recipient_email`,
so no model output can change where an email goes.

A checkpoint keeps only the keys that existed when it was written. Read keys added
later (those about clarifications, confidence, tool counts and open questions) with
`.get` and a default, so a task paused before an upgrade can continue after it.
"""

from typing import TypedDict


class WorkflowState(TypedDict):
    task_id: str
    user_id: str
    prompt: str
    plan: list[str]
    assumptions: list[str]
    clarifying_question: str | None  # set only while the planner waits for an answer
    # The human's decision on the question. Never kept in `decision`, which is what
    # allows a send.
    clarification: dict | None
    clarification_count: int
    clarification_question: str | None  # the question that was answered
    clarification_answer: str | None
    findings: str
    sources: list[str]
    tool_calls: int  # over all research passes
    tool_failures: int
    review_feedback: str | None
    revision_count: int
    review_forced: bool
    review_doubt: str | None  # the last review's feedback, if its confidence was low
    report: str
    email_subject: str
    email_body: str
    open_questions: list[str]
    change_feedback: str | None
    change_request_count: int
    decision: dict | None
    send_result: dict | None
    outcome: str | None


def new_state(*, task_id: str, user_id: str, prompt: str) -> WorkflowState:
    """The input for a task's first run."""
    return WorkflowState(
        task_id=task_id,
        user_id=user_id,
        prompt=prompt,
        plan=[],
        assumptions=[],
        clarifying_question=None,
        clarification=None,
        clarification_count=0,
        clarification_question=None,
        clarification_answer=None,
        findings="",
        sources=[],
        tool_calls=0,
        tool_failures=0,
        review_feedback=None,
        revision_count=0,
        review_forced=False,
        review_doubt=None,
        report="",
        email_subject="",
        email_body="",
        open_questions=[],
        change_feedback=None,
        change_request_count=0,
        decision=None,
        send_result=None,
        outcome=None,
    )
