"""The tools the researcher agent may call, and the single entry point that runs them.

`run_tool` never raises for a tool failure: the model gets "TOOL_ERROR: ..." and
can carry on. Successful output is always wrapped as untrusted content.
"""

from collections.abc import Callable
from typing import Any

from app.config import get_settings
from app.llm import ToolSpec
from app.tools.errors import ToolError
from app.tools.fetch import fetch_page
from app.tools.sanitize import wrap_untrusted
from app.tools.search import MAX_RESULTS_LIMIT, web_search

__all__ = ["TOOL_SPECS", "ToolError", "run_tool"]

TOOL_SPECS: list[ToolSpec] = [
    ToolSpec(
        name="web_search",
        description="Search the web. Returns titles, URLs and snippets of matching pages.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to search for."},
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_RESULTS_LIMIT,
                    "description": "How many results to return (default 5).",
                },
            },
            "required": ["query"],
        },
    ),
    ToolSpec(
        name="fetch_page",
        description="Fetch a public web page and return its visible text (long pages are cut).",
        parameters={
            "type": "object",
            "properties": {"url": {"type": "string", "description": "An http or https URL."}},
            "required": ["url"],
        },
    ),
]


def string_argument(arguments: dict[str, Any], name: str) -> str:
    value = arguments.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"argument {name!r} must be a non-empty string")
    return value


def wrap_result(source: str, text: str) -> str:
    return wrap_untrusted(source, text, max_chars=get_settings().tool_result_max_chars)


def run_web_search(arguments: dict[str, Any]) -> str:
    query = string_argument(arguments, "query")
    try:
        max_results = int(arguments.get("max_results", 5))
    except (TypeError, ValueError):
        raise ToolError("argument 'max_results' must be an integer") from None
    results = web_search(query, max_results=max_results)
    listing = "\n\n".join(f"{r.title}\n{r.url}\n{r.snippet}" for r in results)
    return wrap_result(f"web_search: {query}", listing or "No results.")


def run_fetch_page(arguments: dict[str, Any]) -> str:
    url = string_argument(arguments, "url")
    return wrap_result(url, fetch_page(url))


RUNNERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "web_search": run_web_search,
    "fetch_page": run_fetch_page,
}


def run_tool(name: str, arguments: dict) -> str:
    try:
        runner = RUNNERS.get(name)
        if runner is None:
            raise ToolError(f"unknown tool {name!r}")
        if not isinstance(arguments, dict):
            raise ToolError("tool arguments must be an object")
        return runner(arguments)
    except ToolError as error:
        return f"TOOL_ERROR: {error}"
