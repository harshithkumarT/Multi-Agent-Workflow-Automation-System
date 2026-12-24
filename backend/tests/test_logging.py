import json
import logging

from app.logging import JsonFormatter, bind, configure_logging


def _format(message: str, **kwargs) -> dict:
    record = logging.getLogger("test").makeRecord(
        "test", logging.INFO, __file__, 1, message, (), kwargs.get("exc_info")
    )
    return json.loads(JsonFormatter().format(record))


def test_bound_context_appears_in_json_and_is_removed_afterwards():
    with bind(task_id=42):
        with bind(agent="planner"):
            inner = _format("working")
        outer = _format("still working")
    after = _format("done")

    assert (inner["task_id"], inner["agent"], inner["message"]) == ("42", "planner", "working")
    assert outer["task_id"] == "42" and "agent" not in outer
    assert "task_id" not in after
    assert after["level"] == "INFO" and after["logger"] == "test" and after["timestamp"]


def test_exceptions_stay_on_one_json_line():
    try:
        raise ValueError("boom")
    except ValueError as error:
        payload = _format("failed", exc_info=(type(error), error, error.__traceback__))

    assert "ValueError: boom" in payload["exception"]


def test_configure_logging_is_idempotent():
    configure_logging()
    configure_logging()

    handlers = [h for h in logging.getLogger().handlers if isinstance(h.formatter, JsonFormatter)]
    assert len(handlers) == 1
