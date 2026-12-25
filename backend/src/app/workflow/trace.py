"""What an agent's run took: wall time and the usage of the LLM calls it made."""

import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from functools import wraps
from typing import Any

from app.llm import CallUsage, collect_usage, elapsed_ms
from app.workflow.state import WorkflowState


@dataclass(frozen=True)
class NodeRun:
    started: float
    calls: list[CallUsage]


_current: ContextVar[NodeRun] = ContextVar("node_run")


def measured(node: Callable[[WorkflowState], dict]) -> Callable[[WorkflowState], dict]:
    """Time the node and collect its LLM usage, for `run_metrics` to report.

    A node that runs again starts from nothing, so its numbers describe the new run.
    """

    @wraps(node)
    def run(state: WorkflowState) -> dict:
        with collect_usage() as calls:
            token = _current.set(NodeRun(time.monotonic(), calls))
            try:
                return node(state)
            finally:
                _current.reset(token)

    return run


def run_metrics() -> dict[str, Any]:
    """The `agent.completed` fields every measured node reports; no usage if it made no call."""
    run = _current.get()
    metrics: dict[str, Any] = {"duration_ms": elapsed_ms(run.started)}
    if run.calls:
        metrics.update(
            input_tokens=sum(call.input_tokens for call in run.calls),
            output_tokens=sum(call.output_tokens for call in run.calls),
            # Fixed-point: str() would write a tiny cost as 1.5E-7.
            cost_usd=format(sum((call.cost_usd for call in run.calls), Decimal(0)), "f"),
            model=run.calls[-1].model,
        )
    return metrics
