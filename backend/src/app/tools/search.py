"""Web search through Tavily."""

import logging
from dataclasses import dataclass

from tavily import TavilyClient

from app.config import get_settings
from app.tools.errors import ToolError

SEARCH_TIMEOUT_SECONDS = 15
MAX_RESULTS_LIMIT = 10
MAX_SNIPPET_CHARS = 1000

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str


def web_search(query: str, max_results: int = 5) -> list[SearchResult]:
    query = query.strip()
    if not query:
        raise ToolError("search query is empty")
    api_key = get_settings().tavily_api_key
    if not api_key:
        raise ToolError("web search is not configured")
    max_results = min(max(max_results, 1), MAX_RESULTS_LIMIT)
    try:
        response = TavilyClient(api_key=api_key).search(
            query, max_results=max_results, timeout=SEARCH_TIMEOUT_SECONDS
        )
    except Exception as error:
        # Provider boundary: any failure (network, quota, bad key) is a tool error
        # the agent can report. Details go to the log, not to the model.
        logger.warning("web search failed", exc_info=True)
        raise ToolError(f"web search failed ({type(error).__name__})") from None
    return [
        SearchResult(
            title=str(item.get("title") or ""),
            url=str(item.get("url") or ""),
            snippet=str(item.get("content") or "")[:MAX_SNIPPET_CHARS],
        )
        for item in response.get("results", [])
    ]
