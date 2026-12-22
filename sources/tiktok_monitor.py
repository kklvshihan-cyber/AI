"""TikTok monitor for promo/redeem-code videos with pinned-comment cues, domain extraction, and risk tagging.

Supports compliant data providers:
1. Custom / official TikTok API endpoint (TIKTOK_API_ENDPOINT)
2. Apify TikTok Scraper REST API (APIFY_API_TOKEN)
3. Search engine fallback (site:tiktok.com via Tavily or DuckDuckGo)
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests

from pipeline.config import DEFAULT_TIKTOK_KEYWORDS
from pipeline.dedup import canonicalize_url, extract_external_domains, is_shortlink_domain
from pipeline.schema import RawSignal

logger = logging.getLogger(__name__)

# 从视频描述/评论中提取兑换码、置顶评论或主页链接线索的正则
PINNED_CUE_RE = re.compile(
    r"(?:pinned\s+comment|check\s+comments?|link\s+in\s+bio|bio\s+link|promo\s*code|coupon\s*code|use\s+code|redeem\s+code|置顶评论|评论区|主页链接|兑换码|优惠码)[^.!?\n]{0,120}",
    re.IGNORECASE,
)
PROMO_CODE_RE = re.compile(r"\b(?:code|promo|coupon|voucher)\s*[:：#]?\s*([A-Z0-9_-]{4,20})\b", re.IGNORECASE)
TIKTOK_AUTHOR_RE = re.compile(r"tiktok\.com/(@[A-Za-z0-9._-]+)", re.IGNORECASE)


@dataclass
class TikTokVideo:
    """Standardized TikTok deal candidate with risk/verification annotations."""

    title: str
    description: str
    url: str
    author: str = ""
    created_at: Optional[str] = None
    pinned_comment_hint: str = ""
    external_domains: List[str] = field(default_factory=list)
    verification_status: str = "pending_verification"  # "pending_verification" | "high_risk"
    risk_flags: List[str] = field(default_factory=list)


def extract_pinned_comment_hint(description: str, explicit_comments: Optional[Sequence[str]] = None) -> str:
    """Extract pinned comment or promo-code clues from comments and description."""
    hints: List[str] = []
    if explicit_comments:
        for comment in explicit_comments[:3]:
            cleaned = str(comment).strip()
            if cleaned:
                hints.append(cleaned[:200])

    for match in PINNED_CUE_RE.findall(description or ""):
        cleaned = match.strip()
        if cleaned and cleaned not in hints:
            hints.append(cleaned)

    for code in PROMO_CODE_RE.findall(description or ""):
        tag = f"Detected code: {code}"
        if tag not in hints:
            hints.append(tag)

    return " | ".join(hints)[:350]


def assess_tiktok_risk(
    description: str,
    pinned_comment_hint: str,
    external_domains: Sequence[str],
) -> Tuple[str, List[str]]:
    """Assign verification_status and risk_flags for TikTok UGC videos."""
    flags: List[str] = ["ugc_unverified_source"]
    combined = f"{description} {pinned_comment_hint}".lower()

    short_domains = [d for d in external_domains if is_shortlink_domain(d)]
    if short_domains:
        flags.append(f"suspicious_shortlink:{','.join(short_domains)}")

    if external_domains and not short_domains:
        flags.append(f"external_domains:{','.join(external_domains[:3])}")

    if any(k in combined for k in ("link in bio", "bio link", "dm me", "telegram", "whatsapp", "加群", "私信")):
        flags.append("off_platform_redirect_cue")

    if PROMO_CODE_RE.search(combined) or any(k in combined for k in ("promo code", "coupon", "兑换码", "优惠码")):
        flags.append("unverified_promo_code")

    status = "high_risk" if (short_domains or "off_platform_redirect_cue" in flags) else "pending_verification"
    return status, flags


def _extract_author(url: str, fallback: str = "") -> str:
    if fallback:
        return fallback if fallback.startswith("@") else f"@{fallback}"
    m = TIKTOK_AUTHOR_RE.search(url or "")
    return m.group(1) if m else "@tiktok_user"


def _fetch_via_custom_api(
    keywords: Sequence[str],
    endpoint: str,
    api_key: str = "",
    lookback_hours: int = 24,
    timeout: int = 20,
) -> List[TikTokVideo]:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    videos: List[TikTokVideo] = []
    for kw in keywords:
        try:
            resp = requests.get(
                endpoint,
                headers=headers,
                params={"q": kw, "hours": lookback_hours},
                timeout=timeout,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            logger.warning("[TikTok:API] Query failed (%s): %s", kw, exc)
            continue

        rows = data if isinstance(data, list) else data.get("items", []) or data.get("data", []) or []
        for row in rows:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or row.get("webVideoUrl") or "").strip()
            title = str(row.get("title") or row.get("desc") or "").strip()[:140]
            desc = str(row.get("description") or row.get("desc") or title).strip()
            if not url or not desc:
                continue

            raw_comments = row.get("pinned_comments") or row.get("top_comments") or []
            if isinstance(raw_comments, str):
                raw_comments = [raw_comments]
            pinned_hint = str(row.get("pinned_comment_hint") or "").strip() or extract_pinned_comment_hint(
                desc, explicit_comments=raw_comments
            )

            extra_links = " ".join(str(x) for x in (row.get("external_links") or []))
            ext_domains = extract_external_domains(
                f"{desc} {pinned_hint} {extra_links}",
                exclude_domains={"tiktok.com", "vm.tiktok.com", "vt.tiktok.com"},
            )
            status, flags = assess_tiktok_risk(desc, pinned_hint, ext_domains)
            videos.append(
                TikTokVideo(
                    title=title or f"TikTok video ({kw})",
                    description=desc[:800],
                    url=url,
                    author=_extract_author(url, str(row.get("author", ""))),
                    created_at=str(row.get("created_at")) if row.get("created_at") else None,
                    pinned_comment_hint=pinned_hint,
                    external_domains=ext_domains,
                    verification_status=status,
                    risk_flags=flags,
                )
            )

    logger.info("[TikTok:API] Collected %d video(s).", len(videos))
    return videos


def _fetch_via_apify(
    keywords: Sequence[str],
    apify_token: str,
    actor_id: str = "clockworks~tiktok-scraper",
    timeout: int = 60,
) -> List[TikTokVideo]:
    url = f"https://api.apify.com/v2/acts/{actor_id}/run-sync-get-dataset-items"
    payload: Dict[str, Any] = {
        "searchQueries": list(keywords[:5]),
        "resultsPerPage": 5,
        "shouldDownloadVideos": False,
        "shouldDownloadCovers": False,
    }
    try:
        resp = requests.post(url, params={"token": apify_token}, json=payload, timeout=timeout)
        resp.raise_for_status()
        rows = resp.json()
    except Exception as exc:
        logger.warning("[TikTok:Apify] Actor run failed: %s", exc)
        return []

    videos: List[TikTokVideo] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        vid_url = str(row.get("webVideoUrl") or row.get("url") or "").strip()
        desc = str(row.get("text") or row.get("desc") or "").strip()
        if not vid_url or not desc:
            continue

        author_meta = row.get("authorMeta") or {}
        author_name = str(author_meta.get("name") or "") if isinstance(author_meta, dict) else ""
        bio_link = ""
        if isinstance(author_meta, dict):
            bio_link = str(author_meta.get("bioLink") or author_meta.get("signature") or "")

        pinned_hint = extract_pinned_comment_hint(f"{desc} {bio_link}")
        ext_domains = extract_external_domains(
            f"{desc} {bio_link}",
            exclude_domains={"tiktok.com", "vm.tiktok.com", "vt.tiktok.com"},
        )
        status, flags = assess_tiktok_risk(desc, pinned_hint, ext_domains)
        videos.append(
            TikTokVideo(
                title=desc[:120],
                description=desc[:800],
                url=vid_url,
                author=_extract_author(vid_url, author_name),
                created_at=str(row.get("createTimeISO") or "") or None,
                pinned_comment_hint=pinned_hint,
                external_domains=ext_domains,
                verification_status=status,
                risk_flags=flags,
            )
        )

    logger.info("[TikTok:Apify] Collected %d video(s).", len(videos))
    return videos


def _fetch_via_search_fallback(
    keywords: Sequence[str],
    tavily_api_key: str = "",
    lookback_hours: int = 24,
) -> List[TikTokVideo]:
    queries = [f"site:tiktok.com {kw}" for kw in keywords[:6]]
    raw_results: List[Dict[str, str]] = []

    if tavily_api_key:
        try:
            from tavily import TavilyClient

            client = TavilyClient(api_key=tavily_api_key)
            time_range = "day" if lookback_hours <= 24 else "week"
            for q in queries:
                try:
                    resp = client.search(query=q, search_depth="basic", time_range=time_range, max_results=4)
                    for item in resp.get("results", []) or []:
                        raw_results.append(
                            {
                                "title": str(item.get("title", "")).strip(),
                                "desc": str(item.get("content", "")).strip(),
                                "url": str(item.get("url", "")).strip(),
                                "created_at": str(item.get("published_date") or ""),
                            }
                        )
                except Exception as exc:
                    logger.warning("[TikTok:Tavily] Query failed (%s): %s", q, exc)
        except Exception as exc:
            logger.warning("[TikTok:Tavily] Init failed, trying DuckDuckGo: %s", exc)

    if not raw_results:
        ddgs_cls = None
        try:
            from ddgs import DDGS  # type: ignore

            ddgs_cls = DDGS
        except ImportError:
            try:
                from duckduckgo_search import DDGS  # type: ignore

                ddgs_cls = DDGS
            except ImportError:
                logger.warning("[TikTok:DDG] ddgs not installed; skipping TikTok search fallback.")
                return []

        timelimit = "d" if lookback_hours <= 24 else "w"
        for idx, q in enumerate(queries):
            try:
                with ddgs_cls() as ddgs:
                    for item in ddgs.text(q, timelimit=timelimit, max_results=4):
                        raw_results.append(
                            {
                                "title": str(item.get("title", "")).strip(),
                                "desc": str(item.get("body") or item.get("snippet") or "").strip(),
                                "url": str(item.get("href") or item.get("url") or "").strip(),
                                "created_at": "",
                            }
                        )
            except Exception as exc:
                logger.warning("[TikTok:DDG] Query failed (%s): %s", q, exc)
            if idx < len(queries) - 1:
                time.sleep(0.8)

    videos: List[TikTokVideo] = []
    for row in raw_results:
        url = row["url"]
        title = row["title"]
        desc = row["desc"] or title
        if not url or not desc:
            continue
        pinned_hint = extract_pinned_comment_hint(f"{title} {desc}")
        ext_domains = extract_external_domains(
            f"{title} {desc} {pinned_hint}",
            exclude_domains={"tiktok.com", "vm.tiktok.com", "vt.tiktok.com"},
        )
        status, flags = assess_tiktok_risk(desc, pinned_hint, ext_domains)
        videos.append(
            TikTokVideo(
                title=title[:140] or desc[:120],
                description=desc[:800],
                url=url,
                author=_extract_author(url),
                created_at=row["created_at"] or None,
                pinned_comment_hint=pinned_hint,
                external_domains=ext_domains,
                verification_status=status,
                risk_flags=flags,
            )
        )

    logger.info("[TikTok:Search] Collected %d video(s).", len(videos))
    return videos


def fetch_tiktok_videos(
    keywords: Optional[Sequence[str]] = None,
    lookback_hours: int = 24,
    api_endpoint: str = "",
    api_key: str = "",
    apify_token: str = "",
    apify_actor: str = "clockworks~tiktok-scraper",
    tavily_api_key: str = "",
) -> List[TikTokVideo]:
    """Fetch TikTok promo/code videos using the best configured compliant source."""
    target_keywords = list(keywords or DEFAULT_TIKTOK_KEYWORDS)
    if api_endpoint:
        return _fetch_via_custom_api(
            keywords=target_keywords,
            endpoint=api_endpoint,
            api_key=api_key,
            lookback_hours=lookback_hours,
        )
    if apify_token:
        return _fetch_via_apify(
            keywords=target_keywords,
            apify_token=apify_token,
            actor_id=apify_actor,
        )
    return _fetch_via_search_fallback(
        keywords=target_keywords,
        tavily_api_key=tavily_api_key,
        lookback_hours=lookback_hours,
    )


def collect_tiktok_signals(
    keywords: Optional[Sequence[str]] = None,
    lookback_hours: int = 24,
    api_endpoint: str = "",
    api_key: str = "",
    apify_token: str = "",
    apify_actor: str = "clockworks~tiktok-scraper",
    tavily_api_key: str = "",
) -> List[RawSignal]:
    """Collect TikTok video leads and map them into unified RawSignal items with risk tags."""
    videos = fetch_tiktok_videos(
        keywords=keywords,
        lookback_hours=lookback_hours,
        api_endpoint=api_endpoint,
        api_key=api_key,
        apify_token=apify_token,
        apify_actor=apify_actor,
        tavily_api_key=tavily_api_key,
    )

    signals: List[RawSignal] = []
    for vid in videos:
        text_parts = [f"标题: {vid.title}", f"描述: {vid.description}"]
        if vid.pinned_comment_hint:
            text_parts.append(f"置顶评论/兑换线索: {vid.pinned_comment_hint}")
        if vid.external_domains:
            text_parts.append(f"提取外链域名: {', '.join(vid.external_domains)}")
        text_parts.append(f"风险状态: {vid.verification_status} ({', '.join(vid.risk_flags)})")

        signals.append(
            RawSignal(
                platform="tiktok",
                source_name=f"TikTok:{vid.author}",
                title=vid.title,
                text="\n".join(text_parts),
                url=vid.url,
                canonical_url=canonicalize_url(vid.url),
                author=vid.author,
                created_at=vid.created_at,
                pinned_comment_hint=vid.pinned_comment_hint,
                external_domains=vid.external_domains,
                verification_status=vid.verification_status,
                risk_flags=vid.risk_flags,
            )
        )

    return signals
