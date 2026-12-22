"""RSS monitor covering Business Wire, PR Newswire, Reddit subreddits, and Google News."""

from __future__ import annotations

import calendar
import html
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence

import feedparser
import requests

from pipeline.config import DEAL_KEYWORDS, DEFAULT_RSS_FEEDS
from pipeline.dedup import canonicalize_url, extract_external_domains
from pipeline.schema import RawSignal

logger = logging.getLogger(__name__)

USER_AGENT = "AI-SaaS-Deals-Monitor/2.0 (+https://github.com/ai-saas-deals-monitor)"

BROAD_AI_SAAS_TERMS = (
    "ai",
    "llm",
    "gpt",
    "saas",
    "cloud",
    "api",
    "software",
    "developer",
    "devops",
    "startup",
    "startups",
    "agent",
    "chatbot",
    "hosting",
    "database",
    "crm",
    "workspace",
    "productivity",
    "人工智能",
    "大模型",
    "云计算",
)

TARGETED_DEAL_FEEDS = {
    "GoogleNews-AI-Deals",
    "GoogleNews-SaaS-Credits",
    "Reddit-AppSumo",
    "Reddit-Freebies",
}

VENDOR_SPECIFIC_FEEDS = {
    "Reddit-OpenAI": "OpenAI",
    "Reddit-GoogleGeminiAI": "Google Gemini",
    "Reddit-ClaudeAI": "Anthropic",
    "Reddit-Notion": "Notion",
    "Reddit-AWS": "AWS",
    "Reddit-Cloudflare": "Cloudflare",
}


def _strip_html(text: str) -> str:
    if not text:
        return ""
    unescaped = html.unescape(text)
    without_tags = re.sub(r"<[^>]+>", " ", unescaped)
    return re.sub(r"\s+", " ", without_tags).strip()


def _parse_entry_datetime(entry: feedparser.FeedParserDict) -> Optional[datetime]:
    for attr in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed = entry.get(attr)
        if parsed:
            try:
                ts = calendar.timegm(parsed)
                return datetime.fromtimestamp(ts, tz=timezone.utc)
            except (TypeError, ValueError, OverflowError):
                continue
    return None


def _match_vendors(text_lower: str, vendors: Sequence[str]) -> List[str]:
    matched: List[str] = []
    for vendor in vendors:
        v_lower = vendor.lower()
        if len(v_lower) <= 3:
            if re.search(rf"\b{re.escape(v_lower)}\b", text_lower):
                matched.append(vendor)
        elif v_lower in text_lower:
            matched.append(vendor)
    return matched


def _contains_deal_keyword(text_lower: str) -> bool:
    return any(kw in text_lower for kw in DEAL_KEYWORDS)


def _contains_ai_saas_term(text_lower: str) -> bool:
    for term in BROAD_AI_SAAS_TERMS:
        if len(term) <= 3 and term.isascii():
            if re.search(rf"\b{re.escape(term)}\b", text_lower):
                return True
        elif term in text_lower:
            return True
    return False


def collect_rss_signals(
    vendors: Sequence[str],
    lookback_hours: int = 24,
    feeds: Optional[Dict[str, str]] = None,
    timeout: int = 15,
) -> List[RawSignal]:
    """Fetch RSS feeds with per-feed error isolation and return unified RawSignals."""
    target_feeds = feeds or DEFAULT_RSS_FEEDS
    cutoff = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)
    signals: List[RawSignal] = []

    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
        }
    )

    for feed_name, feed_url in target_feeds.items():
        try:
            resp = session.get(feed_url, timeout=timeout)
            resp.raise_for_status()
            parsed = feedparser.parse(resp.content)
        except Exception as exc:
            logger.warning("[RSS] Failed feed %s (%s): %s", feed_name, feed_url, exc)
            continue

        entries = getattr(parsed, "entries", []) or []
        kept = 0
        for entry in entries:
            title = _strip_html(str(entry.get("title", ""))).strip()
            link = str(entry.get("link", "")).strip()
            if not title or not link:
                continue

            published_dt = _parse_entry_datetime(entry)
            if published_dt is not None and published_dt < cutoff:
                continue

            raw_summary = entry.get("summary") or entry.get("description") or ""
            if not raw_summary and entry.get("content"):
                first = entry.get("content")[0]
                if isinstance(first, dict):
                    raw_summary = first.get("value", "")
            summary = _strip_html(str(raw_summary))[:700]

            combined_lower = f"{title} {summary}".lower()
            matched_vendors = _match_vendors(combined_lower, vendors)
            if feed_name in VENDOR_SPECIFIC_FEEDS:
                implied = VENDOR_SPECIFIC_FEEDS[feed_name]
                if implied not in matched_vendors:
                    matched_vendors.append(implied)

            has_deal_kw = _contains_deal_keyword(combined_lower)
            if feed_name in {"GoogleNews-AI-Deals", "GoogleNews-SaaS-Credits"}:
                keep = True
            elif feed_name in VENDOR_SPECIFIC_FEEDS:
                keep = has_deal_kw
            elif feed_name in TARGETED_DEAL_FEEDS:
                keep = bool(matched_vendors) or _contains_ai_saas_term(combined_lower)
            else:
                keep = has_deal_kw and (bool(matched_vendors) or _contains_ai_saas_term(combined_lower))

            if not keep:
                continue

            is_reddit = feed_name.startswith("Reddit-")
            signals.append(
                RawSignal(
                    platform="reddit" if is_reddit else "rss",
                    source_name=f"RSS:{feed_name}",
                    title=title,
                    text=summary or title,
                    url=link,
                    canonical_url=canonicalize_url(link),
                    author=str(entry.get("author", "")).strip(),
                    created_at=published_dt.isoformat() if published_dt else None,
                    matched_vendors=matched_vendors,
                    external_domains=extract_external_domains(summary, exclude_domains={"reddit.com"}),
                    verification_status="pending_verification" if is_reddit else "normal",
                )
            )
            kept += 1

        logger.info("[RSS] %s: %d entries -> kept %d signals", feed_name, len(entries), kept)

    return signals
