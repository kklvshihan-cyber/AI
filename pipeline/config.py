"""Centralized configuration for all data sources, AI verifier, and notifiers."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, List

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


DEFAULT_VENDORS: List[str] = [
    "OpenAI",
    "ChatGPT",
    "Google Gemini",
    "Gemini",
    "Google Cloud",
    "Anthropic",
    "Claude",
    "Perplexity",
    "Cursor",
    "GitHub Copilot",
    "HubSpot",
    "Notion",
    "Cloudflare",
    "AWS",
    "Microsoft Azure",
    "Vercel",
    "Supabase",
    "Figma",
    "Stripe",
    "Datadog",
    "MongoDB",
    "DigitalOcean",
    "AppSumo",
]

DEAL_KEYWORDS: List[str] = [
    "credit",
    "credits",
    "bundle",
    "discount",
    "promo",
    "promo code",
    "promotion",
    "coupon",
    "deal",
    "deals",
    "offer",
    "offers",
    "bogo",
    "buy one get one",
    "free month",
    "free months",
    "free year",
    "free trial",
    "limited time",
    "limited-time",
    "giveaway",
    "grant",
    "grants",
    "startup program",
    "for startups",
    "perk",
    "perks",
    "voucher",
    "redeem",
    "% off",
    "off ",
    "waived",
    "complimentary",
    "subsidy",
    "partner offer",
    "co-branded",
    "优惠",
    "抵用金",
    "兑换码",
    "免费",
    "联名",
    "买一送一",
    "补贴",
    "折扣",
]

# 可疑/高风险短链与泛跳转聚合域名（用于 TikTok 风险标注与 Gemini 审查拦截）
SUSPICIOUS_SHORTLINK_DOMAINS = {
    "bit.ly",
    "tinyurl.com",
    "tiny.cc",
    "t.ly",
    "rb.gy",
    "cutt.ly",
    "is.gd",
    "v.gd",
    "ow.ly",
    "shorturl.at",
    "rebrand.ly",
    "surl.li",
    "lnkd.in",
    "clk.sh",
    "soo.gd",
    "linktr.ee",
    "beacons.ai",
    "bio.link",
    "linkin.bio",
    "stan.store",
    "t.me",
}

# 默认 RSS 订阅源
DEFAULT_RSS_FEEDS: Dict[str, str] = {
    "BusinessWire-Tech": "https://feed.businesswire.com/rss/home/?rss=G1QFDERJXkJeGVtQXw==",
    "PRNewswire-Tech": "https://www.prnewswire.com/rss/technology-latest-news/technology-latest-news-list.rss",
    "PRNewswire-AI": "https://www.prnewswire.com/rss/news-releases-list.rss",
    "Reddit-OpenAI": "https://www.reddit.com/r/OpenAI/new/.rss",
    "Reddit-GoogleGeminiAI": "https://www.reddit.com/r/GoogleGeminiAI/new/.rss",
    "Reddit-ClaudeAI": "https://www.reddit.com/r/ClaudeAI/new/.rss",
    "Reddit-SaaS": "https://www.reddit.com/r/SaaS/new/.rss",
    "Reddit-Startups": "https://www.reddit.com/r/startups/new/.rss",
    "Reddit-Notion": "https://www.reddit.com/r/Notion/new/.rss",
    "Reddit-AWS": "https://www.reddit.com/r/aws/new/.rss",
    "Reddit-Cloudflare": "https://www.reddit.com/r/CloudFlare/new/.rss",
    "Reddit-AppSumo": "https://www.reddit.com/r/appsumo/new/.rss",
    "Reddit-Freebies": "https://www.reddit.com/r/eFreebies/new/.rss",
    "GoogleNews-AI-Deals": (
        "https://news.google.com/rss/search?"
        "q=(OpenAI+OR+%22Google+Gemini%22+OR+Anthropic+OR+Perplexity)+"
        "(credits+OR+bundle+OR+discount+OR+promo+OR+%22free+month%22+OR+%22buy+one+get+one%22)+when:1d"
        "&hl=en-US&gl=US&ceid=US:en"
    ),
    "GoogleNews-SaaS-Credits": (
        "https://news.google.com/rss/search?"
        "q=(HubSpot+OR+Notion+OR+Cloudflare+OR+AWS+OR+%22Google+Cloud%22)+"
        "(credits+OR+bundle+OR+discount+OR+perks+OR+%22limited+time+free%22)+when:1d"
        "&hl=en-US&gl=US&ceid=US:en"
    ),
}

# 默认搜索 API 检索词
DEFAULT_SEARCH_QUERIES: List[str] = [
    '(OpenAI OR ChatGPT OR "Google Gemini") (credits OR bundle OR discount OR "free month" OR promo OR "buy one get one")',
    '(Anthropic OR Claude OR Perplexity OR Cursor) (credits OR bundle OR free OR promo OR discount)',
    '(HubSpot OR Notion OR Cloudflare OR AWS) ("free credits" OR startup credits OR bundle OR discount OR promo)',
    '("Google Cloud" OR AWS OR Azure OR Cloudflare) ("startup credits" OR grant OR voucher OR "limited time free")',
    '("AI bundle" OR "SaaS bundle" OR "buy one get one") (AI OR SaaS OR cloud OR Notion OR OpenAI OR Gemini)',
    '(OpenAI OR Gemini OR Notion OR HubSpot) (优惠 OR 抵用金 OR 联名 OR 买一送一 OR 限时免费)',
]

# X/Twitter 默认重点监控账号（不带 @）
DEFAULT_X_ACCOUNTS: List[str] = [
    "OpenAI",
    "OpenAIDevs",
    "GoogleDeepMind",
    "GoogleAI",
    "googlecloud",
    "AnthropicAI",
    "perplexity_ai",
    "NotionHQ",
    "HubSpot",
    "Cloudflare",
    "awscloud",
    "AWSstartups",
    "vercel",
    "supabase",
]

# X/Twitter 优惠关键词
DEFAULT_X_KEYWORDS: List[str] = [
    "credits",
    "bundle",
    "discount",
    "promo",
    "free month",
    "free months",
    "limited time",
    "buy one get one",
    "BOGO",
    "startup program",
    "grant",
    "voucher",
    "perks",
]

# TikTok 优惠/兑换码检索关键词
DEFAULT_TIKTOK_KEYWORDS: List[str] = [
    "OpenAI promo code",
    "ChatGPT free month deal",
    "Google Gemini free credits",
    "Notion free promo code",
    "HubSpot startup discount",
    "AWS free credits startup",
    "AI SaaS bundle deal",
]


@dataclass
class Settings:
    """Runtime settings loaded from environment variables."""

    # Gemini
    gemini_api_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", "").strip())
    gemini_model: str = field(default_factory=lambda: os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip())

    # Dedup / State
    state_backend: str = field(default_factory=lambda: os.getenv("STATE_BACKEND", "json").strip().lower())
    seen_db_path: str = field(default_factory=lambda: os.getenv("SEEN_DB_PATH", "data/seen_deals.json").strip())
    sqlite_db_path: str = field(default_factory=lambda: os.getenv("SQLITE_DB_PATH", "data/deals_state.db").strip())
    seen_retention_days: int = field(default_factory=lambda: _env_int("SEEN_RETENTION_DAYS", 90))

    # Fast sources
    lookback_hours: int = field(default_factory=lambda: _env_int("LOOKBACK_HOURS", 24))
    enable_rss: bool = field(default_factory=lambda: _env_bool("ENABLE_RSS", True))
    enable_tavily: bool = field(default_factory=lambda: _env_bool("ENABLE_TAVILY", True))
    enable_ddg: bool = field(default_factory=lambda: _env_bool("ENABLE_DDG", True))
    enable_x: bool = field(default_factory=lambda: _env_bool("ENABLE_X", True))
    enable_tiktok: bool = field(default_factory=lambda: _env_bool("ENABLE_TIKTOK", True))

    tavily_api_key: str = field(default_factory=lambda: os.getenv("TAVILY_API_KEY", "").strip())

    # X/Twitter
    x_bearer_token: str = field(default_factory=lambda: os.getenv("X_BEARER_TOKEN", "").strip())
    x_rsshub_base_url: str = field(default_factory=lambda: os.getenv("X_RSSHUB_BASE_URL", "").strip().rstrip("/"))
    x_extra_accounts: List[str] = field(default_factory=list)

    # TikTok
    tiktok_api_endpoint: str = field(default_factory=lambda: os.getenv("TIKTOK_API_ENDPOINT", "").strip())
    tiktok_api_key: str = field(default_factory=lambda: os.getenv("TIKTOK_API_KEY", "").strip())
    apify_api_token: str = field(default_factory=lambda: os.getenv("APIFY_API_TOKEN", "").strip())
    apify_tiktok_actor: str = field(
        default_factory=lambda: os.getenv("APIFY_TIKTOK_ACTOR", "clockworks~tiktok-scraper").strip()
    )

    # Heavy sources: Official pages snapshot
    enable_official_pages: bool = field(default_factory=lambda: _env_bool("ENABLE_OFFICIAL_PAGES", True))
    official_pages_config: str = field(
        default_factory=lambda: os.getenv("OFFICIAL_PAGES_CONFIG", "config/official_pages.yaml").strip()
    )
    snapshots_dir: str = field(default_factory=lambda: os.getenv("SNAPSHOTS_DIR", "snapshots").strip())
    playwright_timeout_ms: int = field(default_factory=lambda: _env_int("PLAYWRIGHT_TIMEOUT_MS", 25000))
    official_pages_allow_http_fallback: bool = field(
        default_factory=lambda: _env_bool("OFFICIAL_PAGES_ALLOW_HTTP_FALLBACK", True)
    )
    official_pages_skip_initial_baseline: bool = field(
        default_factory=lambda: _env_bool("OFFICIAL_PAGES_SKIP_INITIAL_BASELINE", True)
    )

    # Notifications
    telegram_bot_token: str = field(default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", "").strip())
    telegram_chat_id: str = field(default_factory=lambda: os.getenv("TELEGRAM_CHAT_ID", "").strip())
    webhook_url: str = field(default_factory=lambda: os.getenv("WEBHOOK_URL", "").strip())
    webhook_type: str = field(default_factory=lambda: os.getenv("WEBHOOK_TYPE", "auto").strip().lower())
    dingtalk_secret: str = field(default_factory=lambda: os.getenv("DINGTALK_SECRET", "").strip())
    notify_when_empty: bool = field(default_factory=lambda: _env_bool("NOTIFY_WHEN_EMPTY", False))

    extra_vendors: List[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        raw_extra = os.getenv("EXTRA_VENDORS", "").strip()
        if raw_extra and not self.extra_vendors:
            self.extra_vendors = [v.strip() for v in raw_extra.split(",") if v.strip()]

        raw_x_extra = os.getenv("X_EXTRA_ACCOUNTS", "").strip()
        if raw_x_extra and not self.x_extra_accounts:
            self.x_extra_accounts = [a.strip().lstrip("@") for a in raw_x_extra.split(",") if a.strip()]

    @property
    def all_vendors(self) -> List[str]:
        seen = set()
        merged: List[str] = []
        for vendor in DEFAULT_VENDORS + self.extra_vendors:
            key = vendor.lower()
            if key not in seen:
                seen.add(key)
                merged.append(vendor)
        return merged

    @property
    def all_x_accounts(self) -> List[str]:
        seen = set()
        merged: List[str] = []
        for account in DEFAULT_X_ACCOUNTS + self.x_extra_accounts:
            key = account.lower()
            if key not in seen:
                seen.add(key)
                merged.append(account)
        return merged

    @property
    def search_queries(self) -> List[str]:
        queries = list(DEFAULT_SEARCH_QUERIES)
        if self.extra_vendors:
            vendor_clause = " OR ".join(f'"{v}"' if " " in v else v for v in self.extra_vendors[:6])
            queries.append(f"({vendor_clause}) (credits OR bundle OR discount OR promo OR free)")
        return queries
