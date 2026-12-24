"""Run the dataset through the agents, judge the reports and record what they cost.

Each row runs the real graph up to the approval gate on an in-memory checkpointer
and is never resumed from there, so no email is sent. A clarifying question from the
planner is passed over: the agents continue with their assumptions. Long-term memory is
switched off, so a run does not depend on the runs before it.

    uv run python -m evals.run --out evals/results/<timestamp>.json

Exit status: 0 passed; 1 mean relevance below the threshold or a row failed;
2 the run could not start.
"""

import argparse
import logging
import os
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from statistics import fmean

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from pydantic import BaseModel, Field, ValidationError, computed_field
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from app.config import Settings, get_settings
from app.db import sync_session
from app.llm import LLM, build_llm, set_llm_for_tests
from app.memory import set_memory_store_for_tests
from app.models import LlmCall
from app.workflow.graph import build_graph
from app.workflow.state import new_state
from evals import judge
from evals.store import EVAL_USER_EMAIL, create_eval_task, eval_user_id

__all__ = ["EVAL_USER_EMAIL", "Report", "Row", "create_eval_task", "evaluate", "load_rows", "main"]

MIN_MEAN_RELEVANCE = 3.5
DEFAULT_DATASET = Path(__file__).with_name("dataset.jsonl")
RESULTS_DIR = Path(__file__).with_name("results")
ERROR_CHARS = 500

logger = logging.getLogger(__name__)


class Row(BaseModel):
    id: str = Field(min_length=1)
    prompt: str = Field(min_length=1, max_length=4000)  # the API's prompt limit
    must_mention: list[str]
    rubric: str = Field(min_length=1)


class RowResult(BaseModel):
    id: str
    task_id: uuid.UUID | None  # None if the row's task could not be created
    error: str | None = None
    report: str = ""
    scores: judge.Score | None = None
    must_mention_hit_rate: float = 0.0
    source_count: int = 0
    # The workflow's usage; the judge's spend is kept apart.
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: Decimal = Decimal(0)
    judge_cost_usd: Decimal = Decimal(0)
    latency_ms: int = 0  # the workflow, start to approval gate

    @property
    def produced_report(self) -> bool:
        return bool(self.report)


class Means(BaseModel):
    """None where no row has the value."""

    relevance: float | None
    grounding: float | None
    completeness: float | None
    must_mention_hit_rate: float | None
    source_count: float | None
    input_tokens: float | None
    output_tokens: float | None
    cost_usd: float | None
    latency_ms: float | None


class Report(BaseModel):
    started_at: datetime
    model: str
    rows: list[RowResult]
    means: Means

    @computed_field
    @property
    def failed_rows(self) -> int:
        return sum(row.error is not None for row in self.rows)

    @computed_field
    @property
    def total_cost_usd(self) -> Decimal:
        return sum((row.cost_usd + row.judge_cost_usd for row in self.rows), Decimal(0))

    @computed_field
    @property
    def passed(self) -> bool:
        relevance = self.means.relevance
        return self.failed_rows == 0 and relevance is not None and relevance >= MIN_MEAN_RELEVANCE


class NoMemory:
    def add(self, user_id: uuid.UUID, task_id: uuid.UUID, content: str) -> bool:
        return False

    def search(self, user_id: uuid.UUID, query: str, k: int = 3) -> list[str]:
        return []

    def has_task(self, task_id: uuid.UUID) -> bool:
        return False


@contextmanager
def graph_dependencies(llm: LLM) -> Iterator[None]:
    """Point the graph's nodes at `llm` and no memory; restore the defaults after.

    These are process-wide: never call `evaluate` inside a serving process.
    """
    set_llm_for_tests(llm)
    set_memory_store_for_tests(NoMemory())
    try:
        yield
    finally:
        set_llm_for_tests(None)
        set_memory_store_for_tests(None)


def load_rows(path: Path) -> list[Row]:
    rows: list[Row] = []
    seen: set[str] = set()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = Row.model_validate_json(line)
        except ValidationError as error:
            raise ValueError(f"{path.name} line {number}: {error}") from None
        if row.id in seen:
            raise ValueError(f"{path.name} line {number}: duplicate id {row.id!r}")
        seen.add(row.id)
        rows.append(row)
    return rows


def hit_rate(report: str, must_mention: list[str]) -> float:
    """The share of required terms the report contains, ignoring case."""
    if not must_mention:
        return 1.0
    text = report.casefold()
    return sum(term.casefold() in text for term in must_mention) / len(must_mention)


def usage(task_id: uuid.UUID) -> dict:
    is_judge = LlmCall.agent == judge.AGENT
    query = (
        select(
            is_judge,
            func.sum(LlmCall.input_tokens),
            func.sum(LlmCall.output_tokens),
            func.sum(LlmCall.cost_usd),
        )
        .where(LlmCall.task_id == task_id)
        .group_by(is_judge)
    )
    totals: dict = {}
    with sync_session() as session:
        for judged, input_tokens, output_tokens, cost in session.execute(query):
            if judged:
                totals["judge_cost_usd"] = cost
            else:
                totals.update(input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost)
        session.commit()
    return totals


def describe(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"[:ERROR_CHARS]


def evaluate_row(row: Row, llm: LLM, user_id: uuid.UUID) -> RowResult:
    """Run and judge one row. A failure is recorded on the result, never raised."""
    try:
        task_id = create_eval_task(row.prompt, user_id)
    except SQLAlchemyError as error:
        logger.warning("eval row %s: could not create its task", row.id, exc_info=True)
        return RowResult(id=row.id, task_id=None, error=f"database: {describe(error)}")
    result = RowResult(id=row.id, task_id=task_id)
    graph = build_graph(InMemorySaver())
    config = {"configurable": {"thread_id": str(task_id)}}
    state = new_state(task_id=str(task_id), user_id=str(user_id), prompt=row.prompt)

    started = time.monotonic()
    try:
        # Stops at the approval gate. Never resumed from there, so the sender never runs.
        graph.invoke(state, config)
        interrupts = graph.get_state(config).interrupts
        if interrupts and interrupts[0].value["kind"] == "clarification":
            graph.invoke(Command(resume={"status": "approved", "feedback": None}), config)
    except Exception as error:
        logger.warning("eval row %s failed", row.id, exc_info=True)
        result.error = describe(error)
    result.latency_ms = round((time.monotonic() - started) * 1000)

    values = graph.get_state(config).values
    result.source_count = len(values.get("sources", []))
    if result.error is None:
        result.report = values.get("report", "")
        if not result.report:
            result.error = "the graph produced no report"

    if result.produced_report:
        result.must_mention_hit_rate = hit_rate(result.report, row.must_mention)
        try:
            result.scores = judge.score(
                llm,
                prompt=row.prompt,
                report=result.report,
                rubric=row.rubric,
                evidence="\n".join([values["findings"], "Sources:", *values["sources"]]),
                task_id=task_id,
            )
        except Exception as error:
            logger.warning("judging eval row %s failed", row.id, exc_info=True)
            result.error = f"judge: {describe(error)}"

    try:
        totals = usage(task_id)
    except SQLAlchemyError as error:
        logger.warning("eval row %s: could not read its usage", row.id, exc_info=True)
        totals = {}
        if result.error is None:
            result.error = f"usage: {describe(error)}"
    return result.model_copy(update=totals)


def mean(values: Sequence[float | Decimal]) -> float | None:
    return fmean(values) if values else None


def summarise(results: list[RowResult]) -> Means:
    reported = [r for r in results if r.produced_report]
    scores = [r.scores for r in results if r.scores is not None]
    return Means(
        relevance=mean([s.relevance for s in scores]),
        grounding=mean([s.grounding for s in scores]),
        completeness=mean([s.completeness for s in scores]),
        must_mention_hit_rate=mean([r.must_mention_hit_rate for r in reported]),
        source_count=mean([r.source_count for r in reported]),
        input_tokens=mean([r.input_tokens for r in results]),
        output_tokens=mean([r.output_tokens for r in results]),
        cost_usd=mean([r.cost_usd for r in results]),
        latency_ms=mean([r.latency_ms for r in results]),
    )


def evaluate(
    rows: Sequence[Row | dict], llm: LLM, on_row: Callable[[Report], None] | None = None
) -> Report:
    """Run every row through the graph and the judge, one at a time.

    `on_row` gets the report so far after each row, so a long run that stops early
    keeps what it paid for.
    """
    parsed = [Row.model_validate(row) for row in rows]
    started_at = datetime.now(UTC)
    model = getattr(llm, "model", type(llm).__name__)
    user_id = eval_user_id()
    results: list[RowResult] = []

    def report() -> Report:
        return Report(
            started_at=started_at, model=model, rows=list(results), means=summarise(results)
        )

    with graph_dependencies(llm):
        for row in parsed:
            results.append(evaluate_row(row, llm, user_id))
            if on_row is not None:
                on_row(report())
    return report()


def out_problem(out: Path) -> str | None:
    """Why the report cannot be written to `out`, or None. Checked before any paid call."""
    if out.is_dir():
        return f"--out {out} is a directory; give the path of a .json file"
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        return f"cannot create {out.parent}: {error.strerror or error}"
    if not os.access(out.parent, os.W_OK | os.X_OK):
        return f"{out.parent} is not writable"
    if out.exists() and not os.access(out, os.W_OK):
        return f"{out} is not writable"
    return None


def write_report(out: Path, report: Report) -> None:
    """Replace `out` in one step, so a reader never sees half a report."""
    partial = out.with_name(out.name + ".partial")
    partial.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    partial.replace(out)


def shown(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def print_summary(report: Report) -> None:
    for row in report.rows:
        s = row.scores
        scored = (
            f"relevance {s.relevance} grounding {s.grounding} completeness {s.completeness}"
            if s
            else "not scored"
        )
        print(
            f"{row.id}: {scored}, mentions {row.must_mention_hit_rate:.0%}, "
            f"sources {row.source_count}, tokens {row.input_tokens}+{row.output_tokens}, "
            f"${row.cost_usd:.4f}, {row.latency_ms} ms"
            + (f"\n  FAILED {row.error}" if row.error else "")
        )
    means = report.means
    print(
        f"mean relevance {shown(means.relevance)} (needs {MIN_MEAN_RELEVANCE}), "
        f"grounding {shown(means.grounding)}, completeness {shown(means.completeness)}, "
        f"mentions {shown(means.must_mention_hit_rate)}; {report.failed_rows} failed; "
        f"total ${report.total_cost_usd:.4f}: {'PASS' if report.passed else 'FAIL'}"
    )


def missing_keys(settings: Settings) -> list[str]:
    """The API keys a run needs that are not set."""
    missing = []
    if settings.active_llm_provider is None:
        chosen = settings.llm_provider
        missing.append(
            "GROQ_API_KEY or GEMINI_API_KEY" if chosen == "auto" else f"{chosen.upper()}_API_KEY"
        )
    if not settings.tavily_api_key:
        missing.append("TAVILY_API_KEY")
    return missing


def cannot_start(message: str) -> int:
    print(f"evals: {message}", file=sys.stderr)
    return 2


def main(argv: Sequence[str] | None = None, *, llm: LLM | None = None) -> int:
    """The command line. `llm` replaces the real client, and its key check, in tests."""
    parser = argparse.ArgumentParser(prog="python -m evals.run", description=__doc__)
    parser.add_argument("--out", type=Path, help="where to write the JSON report")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    args = parser.parse_args(argv)
    out = args.out or RESULTS_DIR / f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    # Before any paid call, so a bad path cannot waste a run.
    problem = out_problem(out)
    if problem is not None:
        return cannot_start(problem)

    try:
        if llm is None:
            settings = get_settings()
            missing = missing_keys(settings)
            if missing:
                return cannot_start(
                    f"{' and '.join(missing)} not set; add to the environment or backend/.env"
                )
            llm = build_llm(settings)
        rows = load_rows(args.dataset)
        report = evaluate(rows, llm, on_row=lambda so_far: write_report(out, so_far))
        write_report(out, report)
    except SQLAlchemyError as error:
        logger.debug("database error", exc_info=True)
        return cannot_start(
            f"could not use the database ({type(error).__name__}); check that Postgres is "
            "running, DATABASE_URL is right and `alembic upgrade head` has run"
        )
    except ValidationError as error:  # settings; its default text quotes values, secrets too
        problems = error.errors(include_input=False, include_url=False)
        return cannot_start("invalid settings: " + "; ".join(p["msg"] for p in problems))
    except (OSError, ValueError) as error:  # ValueError: a bad dataset
        return cannot_start(str(error))

    print_summary(report)
    print(f"written to {out}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
