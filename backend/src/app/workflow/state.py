"""The state the workflow graph checkpoints between steps.

It never holds the email recipient: the sender reads that from `tasks.recipient_email`,
so no model output can change where an email goes.
"""

from typing import TypedDict


class WorkflowState(TypedDict):
    task_id: str
    user_id: str
    prompt: str
    plan: list[str]
    findings: str
    sources: list[str]
    review_feedback: str | None
    revision_count: int
    review_forced: bool
    report: str
    email_subject: str
    email_body: str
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
        findings="",
        sources=[],
        review_feedback=None,
        revision_count=0,
        review_forced=False,
        report="",
        email_subject="",
        email_body="",
        change_feedback=None,
        change_request_count=0,
        decision=None,
        send_result=None,
        outcome=None,
    )
