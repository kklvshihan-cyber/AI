"""Search API monitor supporting Tavily and DuckDuckGo Search (24h lookback)."""

from __future__ import annotations

import logging
import time
from typing import List, Sequence

from pipeline.dedup import canonicalize_url, extract_external_domains
from pipeline.schema import RawSignal

logger = logging.getLogger(__name__)


def _days_from_hours(lookback_hours: int) -> int:
    return max(1, (lookback_hours + 23) // 24)


def _ddg_timelimit(lookback_hours: int) -> str:
    if lookback_hours <= 24:
        return "d"
    if lookback_hours <= 168:
        return "w"
    return "m"


def _search_tavily(
    queries: Sequence[str],
    api_key: str,
    lookback_hours: int = 24,
    max_results_per_query: int = 6,
) -> List[RawSignal]:
    try:
        from tavily import TavilyClient
    except ImportError:
        logger.warning("[Tavily] tavily-python not installed; skipping.")
        return []

    client = TavilyClient(api_key=api_key)
    days = _days_from_hours(lookback_hours)
    time_range = "day" if days <= 1 else ("week" if days <= 7 else "month")
    signals: List[RawSignal] = []

    for query in queries:
        try:
            try:
                response = client.search(
                    query=query,
                    search_depth="basic",
                    time_range=time_range,
                    max_results=max_results_per_query,
                )
            except TypeError:
                response = client.search(
                    query=query,
                    search_depth="basic",
                    topic="news",
                    days=days,
                    max_results=max_results_per_query,
                )
        except Exception as exc:
            logger.warning("[Tavily] Query failed (%s): %s", query[:60], exc)
            continue

        results = response.get("results", []) if isinstance(response, dict) else []
        for res in results:
            title = str(res.get("title", "")).strip()
            url = str(res.get("url", "")).strip()
            content = str(res.get("content", "")).strip()[:700]
            published = res.get("published_date")
            if not title or not url:
                continue
            signals.append(
                RawSignal(
                    platform="search",
                    source_name="Search:Tavily",
                    title=title,
                    text=content or title,
                    url=url,
                    canonical_url=canonicalize_url(url),
                    created_at=str(published) if published else None,
                    external_domains=extract_external_domains(content),
                )
            )
        logger.info("[Tavily] %d results for query: %s", len(results), query[:70])

    return signals


def _search_duckduckgo(
    queries: Sequence[str],
    lookback_hours: int = 24,
    max_results_per_query: int = 6,
) -> List[RawSignal]:
    ddgs_cls = None
    try:
        from ddgs import DDGS  # type: ignore

        ddgs_cls = DDGS
    except ImportError:
        try:
            from duckduckgo_search import DDGS  # type: ignore

            ddgs_cls = DDGS
        except ImportError:
            logger.warning("[DuckDuckGo] Neither ddgs nor duckduckgo_search installed; skipping.")
            return []

    timelimit = _ddg_timelimit(lookback_hours)
    signals: List[RawSignal] = []

    for idx, query in enumerate(queries):
        try:
            with ddgs_cls() as ddgs:
                results = list(ddgs.text(query, timelimit=timelimit, max_results=max_results_per_query))
        except Exception as exc:
            logger.warning("[DuckDuckGo] Query failed (%s): %s", query[:60], exc)
            continue

        for res in results:
            title = str(res.get("title", "")).strip()
            url = str(res.get("href") or res.get("url") or "").strip()
            body = str(res.get("body") or res.get("snippet") or "").strip()[:700]
            if not title or not url:
                continue
            signals.append(
                RawSignal(
                    platform="search",
                    source_name="Search:DuckDuckGo",
                    title=title,
                    text=body or title,
                    url=url,
                    canonical_url=canonicalize_url(url),
                    external_domains=extract_external_domains(body),
                )
            )

        logger.info("[DuckDuckGo] %d results for query: %s", len(results), query[:70])
        if idx < len(queries) - 1:
            time.sleep(0.8)

    return signals


def collect_search_signals(
    queries: Sequence[str],
    tavily_api_key: str = "",
    enable_tavily: bool = True,
    enable_ddg: bool = True,
    lookback_hours: int = 24,
) -> List[RawSignal]:
    """Collect recent signals via Tavily and/or DuckDuckGo Search."""
    signals: List[RawSignal] = []
    used_tavily = False

    if enable_tavily and tavily_api_key:
        signals.extend(_search_tavily(queries=queries, api_key=tavily_api_key, lookback_hours=lookback_hours))
        used_tavily = True
    elif enable_tavily and not tavily_api_key:
        logger.info("[Search] TAVILY_API_KEY not set; falling back to DuckDuckGo.")

    if enable_ddg:
        signals.extend(_search_duckduckgo(queries=queries, lookback_hours=lookback_hours))
    elif not used_tavily:
        logger.warning("[Search] Both Tavily and DuckDuckGo are disabled or unconfigured.")

    return signals
