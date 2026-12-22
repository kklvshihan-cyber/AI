"""X/Twitter monitor fetching 24h deal posts by target accounts and promo keywords.

Supports three compliant providers (in priority order):
1. Official X API v2 recent search (requires X_BEARER_TOKEN)
2. Self-hosted RSSHub / Nitter user RSS feeds (requires X_RSSHUB_BASE_URL)
3. Search engine fallback (site:x.com via Tavily or DuckDuckGo)
"""

from __future__ import annotations

import calendar
import html
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence

import feedparser
import requests

from pipeline.config import DEAL_KEYWORDS, DEFAULT_X_ACCOUNTS, DEFAULT_X_KEYWORDS
from pipeline.dedup import canonicalize_url, extract_external_domains
from pipeline.schema import RawSignal

logger = logging.getLogger(__name__)

X_RECENT_SEARCH_URL = "https://api.x.com/2/tweets/search/recent"
X_HANDLE_FROM_URL_RE = re.compile(r"(?:x\.com|twitter\.com)/([A-Za-z0-9_]{1,20})/status/\d+", re.IGNORECASE)


@dataclass
class XPost:
    """Standardized X/Twitter post record."""

    author: str
    text: str
    url: str
    created_at: Optional[str] = None


def _strip_html(raw: str) -> str:
    if not raw:
        return ""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(raw))).strip()


def _matches_keywords(text: str, keywords: Sequence[str]) -> bool:
    lower = text.lower()
    return any(kw.lower() in lower for kw in keywords)


def _fetch_via_x_api_v2(
    accounts: Sequence[str],
    keywords: Sequence[str],
    bearer_token: str,
    lookback_hours: int = 24,
    timeout: int = 15,
) -> List[XPost]:
    start_time = (datetime.now(timezone.utc) - timedelta(hours=lookback_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    headers = {"Authorization": f"Bearer {bearer_token}"}
    kw_clause = " OR ".join(f'"{k}"' if " " in k else k for k in keywords[:8])
    posts: List[XPost] = []

    # X API v2 单条 query 长度有限（Basic/Pro 为 512 字符），每 5 个账号分一组查询
    batch_size = 5
    for idx in range(0, len(accounts), batch_size):
        group = accounts[idx : idx + batch_size]
        from_clause = " OR ".join(f"from:{acc.lstrip('@')}" for acc in group)
        query = f"({from_clause}) ({kw_clause}) -is:retweet"
        params = {
            "query": query,
            "start_time": start_time,
            "max_results": 25,
            "tweet.fields": "created_at,author_id,entities",
            "expansions": "author_id",
            "user.fields": "username",
        }
        try:
            resp = requests.get(X_RECENT_SEARCH_URL, headers=headers, params=params, timeout=timeout)
            if resp.status_code == 429:
                logger.warning("[X:APIv2] Rate limited on account batch %s; skipping remaining X API batches.", group)
                break
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            logger.warning("[X:APIv2] Query failed for accounts %s: %s", group, exc)
            continue

        users_by_id: Dict[str, str] = {}
        for user in payload.get("includes", {}).get("users", []) or []:
            uid = str(user.get("id", ""))
            uname = str(user.get("username", ""))
            if uid and uname:
                users_by_id[uid] = uname

        for tweet in payload.get("data", []) or []:
            tid = str(tweet.get("id", "")).strip()
            text = str(tweet.get("text", "")).strip()
            created_at = tweet.get("created_at")
            username = users_by_id.get(str(tweet.get("author_id", "")), "unknown")
            if not tid or not text:
                continue

            # 尽量将 t.co 展开为 X API entities 中提供的真实 expanded_url
            expanded_urls = [
                u.get("expanded_url", "")
                for u in (tweet.get("entities", {}).get("urls", []) or [])
                if u.get("expanded_url")
            ]
            enriched_text = text
            if expanded_urls:
                enriched_text = f"{text}\nLinks: {' '.join(expanded_urls)}"

            posts.append(
                XPost(
                    author=f"@{username}",
                    text=enriched_text,
                    url=f"https://x.com/{username}/status/{tid}",
                    created_at=str(created_at) if created_at else None,
                )
            )

    logger.info("[X:APIv2] Collected %d post(s) from %d target accounts.", len(posts), len(accounts))
    return posts


def _fetch_via_rsshub(
    accounts: Sequence[str],
    keywords: Sequence[str],
    rsshub_base_url: str,
    lookback_hours: int = 24,
    timeout: int = 15,
) -> List[XPost]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)
    posts: List[XPost] = []
    session = requests.Session()
    session.headers.update({"User-Agent": "AI-SaaS-Deals-Monitor/2.0"})

    for acc in accounts:
        handle = acc.lstrip("@")
        feed_url = f"{rsshub_base_url.rstrip('/')}/twitter/user/{handle}"
        try:
            resp = session.get(feed_url, timeout=timeout)
            resp.raise_for_status()
            parsed = feedparser.parse(resp.content)
        except Exception as exc:
            logger.warning("[X:RSSHub] Failed @%s (%s): %s", handle, feed_url, exc)
            continue

        for entry in getattr(parsed, "entries", []) or []:
            published = entry.get("published_parsed") or entry.get("updated_parsed")
            created_dt: Optional[datetime] = None
            if published:
                try:
                    created_dt = datetime.fromtimestamp(calendar.timegm(published), tz=timezone.utc)
                    if created_dt < cutoff:
                        continue
                except (TypeError, ValueError, OverflowError):
                    created_dt = None

            title = _strip_html(str(entry.get("title", "")))
            desc = _strip_html(str(entry.get("summary", "")))
            text = desc if len(desc) >= len(title) else title
            url = str(entry.get("link", "")).strip()
            if not text or not url:
                continue
            if not _matches_keywords(text, keywords):
                continue

            posts.append(
                XPost(
                    author=f"@{handle}",
                    text=text[:800],
                    url=url,
                    created_at=created_dt.isoformat() if created_dt else None,
                )
            )

    logger.info("[X:RSSHub] Collected %d post(s) from %d target accounts.", len(posts), len(accounts))
    return posts


def _fetch_via_search_fallback(
    accounts: Sequence[str],
    keywords: Sequence[str],
    tavily_api_key: str = "",
    lookback_hours: int = 24,
) -> List[XPost]:
    """Fallback querying recent 24h site:x.com posts via Tavily or DuckDuckGo."""
    posts: List[XPost] = []
    kw_clause = " OR ".join(f'"{k}"' if " " in k else k for k in keywords[:6])
    queries: List[str] = []

    # 按每 4 个账号合并一次检索，控制调用次数
    for idx in range(0, len(accounts), 4):
        group = accounts[idx : idx + 4]
        acc_clause = " OR ".join(f"site:x.com/{acc.lstrip('@')}" for acc in group)
        queries.append(f"({acc_clause}) ({kw_clause})")

    # 追加一条泛 AI/SaaS 优惠的 X 检索，覆盖官方列表之外的突发联名/福利
    queries.append(f'site:x.com (OpenAI OR Gemini OR Notion OR HubSpot OR AWS OR Cloudflare) ({kw_clause})')

    if tavily_api_key:
        try:
            from tavily import TavilyClient

            client = TavilyClient(api_key=tavily_api_key)
            time_range = "day" if lookback_hours <= 24 else "week"
            for q in queries:
                try:
                    resp = client.search(query=q, search_depth="basic", time_range=time_range, max_results=5)
                except Exception as exc:
                    logger.warning("[X:Tavily] Query failed (%s): %s", q[:60], exc)
                    continue
                for res in resp.get("results", []) or []:
                    url = str(res.get("url", "")).strip()
                    text = f"{res.get('title', '')} - {res.get('content', '')}".strip(" -")
                    if not url or not text:
                        continue
                    author = _extract_author_from_url(url)
                    posts.append(
                        XPost(
                            author=author,
                            text=text[:800],
                            url=url,
                            created_at=str(res.get("published_date")) if res.get("published_date") else None,
                        )
                    )
            logger.info("[X:Tavily] Collected %d post(s).", len(posts))
            return posts
        except Exception as exc:
            logger.warning("[X:Tavily] Fallback failed, trying DuckDuckGo: %s", exc)

    # DuckDuckGo fallback
    ddgs_cls = None
    try:
        from ddgs import DDGS  # type: ignore

        ddgs_cls = DDGS
    except ImportError:
        try:
            from duckduckgo_search import DDGS  # type: ignore

            ddgs_cls = DDGS
        except ImportError:
            logger.warning("[X:DDG] ddgs not installed; skipping X search fallback.")
            return []

    timelimit = "d" if lookback_hours <= 24 else "w"
    for idx, q in enumerate(queries):
        try:
            with ddgs_cls() as ddgs:
                results = list(ddgs.text(q, timelimit=timelimit, max_results=5))
        except Exception as exc:
            logger.warning("[X:DDG] Query failed (%s): %s", q[:60], exc)
            continue
        for res in results:
            url = str(res.get("href") or res.get("url") or "").strip()
            text = f"{res.get('title', '')} - {res.get('body', '')}".strip(" -")
            if not url or not text:
                continue
            posts.append(
                XPost(
                    author=_extract_author_from_url(url),
                    text=text[:800],
                    url=url,
                    created_at=None,
                )
            )
        if idx < len(queries) - 1:
            time.sleep(0.8)

    logger.info("[X:DDG] Collected %d post(s).", len(posts))
    return posts


def _extract_author_from_url(url: str) -> str:
    match = X_HANDLE_FROM_URL_RE.search(url or "")
    if match:
        return f"@{match.group(1)}"
    return "@unknown"


def fetch_x_posts(
    accounts: Optional[Sequence[str]] = None,
    keywords: Optional[Sequence[str]] = None,
    lookback_hours: int = 24,
    bearer_token: str = "",
    rsshub_base_url: str = "",
    tavily_api_key: str = "",
) -> List[XPost]:
    """Fetch recent X/Twitter posts matching target accounts and promo keywords."""
    target_accounts = list(accounts or DEFAULT_X_ACCOUNTS)
    target_keywords = list(keywords or DEFAULT_X_KEYWORDS or DEAL_KEYWORDS)

    if bearer_token:
        return _fetch_via_x_api_v2(
            accounts=target_accounts,
            keywords=target_keywords,
            bearer_token=bearer_token,
            lookback_hours=lookback_hours,
        )
    if rsshub_base_url:
        return _fetch_via_rsshub(
            accounts=target_accounts,
            keywords=target_keywords,
            rsshub_base_url=rsshub_base_url,
            lookback_hours=lookback_hours,
        )
    return _fetch_via_search_fallback(
        accounts=target_accounts,
        keywords=target_keywords,
        tavily_api_key=tavily_api_key,
        lookback_hours=lookback_hours,
    )


def collect_x_signals(
    accounts: Optional[Sequence[str]] = None,
    keywords: Optional[Sequence[str]] = None,
    lookback_hours: int = 24,
    bearer_token: str = "",
    rsshub_base_url: str = "",
    tavily_api_key: str = "",
) -> List[RawSignal]:
    """Collect X/Twitter posts and map them into the unified RawSignal schema."""
    target_accounts_lower = {a.lstrip("@").lower() for a in (accounts or DEFAULT_X_ACCOUNTS)}
    posts = fetch_x_posts(
        accounts=accounts,
        keywords=keywords,
        lookback_hours=lookback_hours,
        bearer_token=bearer_token,
        rsshub_base_url=rsshub_base_url,
        tavily_api_key=tavily_api_key,
    )

    signals: List[RawSignal] = []
    for post in posts:
        handle_clean = post.author.lstrip("@").lower()
        is_official_handle = handle_clean in target_accounts_lower
        ext_domains = extract_external_domains(post.text, exclude_domains={"x.com", "twitter.com", "t.co"})
        first_line = post.text.splitlines()[0][:120] if post.text else f"X post by {post.author}"

        signals.append(
            RawSignal(
                platform="x",
                source_name=f"X:{post.author}",
                title=f"[{post.author}] {first_line}",
                text=post.text,
                url=post.url,
                canonical_url=canonicalize_url(post.url),
                author=post.author,
                created_at=post.created_at,
                external_domains=ext_domains,
                verification_status="normal" if is_official_handle else "pending_verification",
                extra={"is_tracked_official_account": is_official_handle},
            )
        )

    return signals
