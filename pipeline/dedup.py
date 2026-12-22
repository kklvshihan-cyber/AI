"""Unified URL canonicalization, offer fingerprinting, and JSON/SQLite deduplication stores."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from abc import ABC, abstractmethod
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from pipeline.config import SUSPICIOUS_SHORTLINK_DOMAINS

logger = logging.getLogger(__name__)

# 清洗广告、社媒与分享追踪参数，生成稳定的 canonical_url
TRACKING_QUERY_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "utm_id",
    "utm_name",
    "utm_reader",
    "utm_viz_id",
    "utm_pubreferrer",
    "ref",
    "ref_src",
    "ref_url",
    "fbclid",
    "gclid",
    "dclid",
    "msclkid",
    "yclid",
    "mc_cid",
    "mc_eid",
    "igshid",
    "spm",
    "si",
    "s",
    "t",
    "is_from_webapp",
    "sender_device",
    "web_id",
    "_r",
}

URL_REGEX = re.compile(r"https?://[^\s<>\"'\]\)]+", re.IGNORECASE)


def canonicalize_url(url: str) -> str:
    """Clean UTM/tracking parameters, normalize host/scheme/path, and return canonical_url."""
    if not url:
        return ""
    cleaned = url.strip().rstrip(".,);]")
    try:
        parsed = urlparse(cleaned)
        scheme = (parsed.scheme or "https").lower()
        netloc = parsed.netloc.lower()
        if netloc.startswith("www."):
            netloc = netloc[4:]
        # 统一 twitter.com 与 x.com，避免同一推文跨域名重复
        if netloc in {"twitter.com", "mobile.twitter.com", "mobile.x.com"}:
            netloc = "x.com"
        path = re.sub(r"/+$", "", parsed.path or "")
        filtered_params = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=False)
            if k.lower() not in TRACKING_QUERY_PARAMS and not k.lower().startswith("utm_")
        ]
        filtered_params.sort()
        query = urlencode(filtered_params)
        return urlunparse((scheme, netloc, path, "", query, ""))
    except Exception:
        return cleaned.lower()


# 兼容旧别名
normalize_url = canonicalize_url


def extract_domain(url: str) -> str:
    """Extract normalized lowercase domain from a URL (without www.)."""
    if not url:
        return ""
    try:
        netloc = urlparse(url.strip()).netloc.lower()
        if ":" in netloc:
            netloc = netloc.split(":", 1)[0]
        if netloc.startswith("www."):
            netloc = netloc[4:]
        return netloc
    except Exception:
        return ""


def extract_urls_from_text(text: str) -> List[str]:
    """Extract all HTTP(S) URLs found in free-form text."""
    if not text:
        return []
    seen = set()
    urls: List[str] = []
    for match in URL_REGEX.findall(text):
        cleaned = match.rstrip(".,;:!?)]}\"'")
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            urls.append(cleaned)
    return urls


def extract_external_domains(text: str, exclude_domains: Optional[set[str]] = None) -> List[str]:
    """Extract unique external domains referenced inside text."""
    excluded = {d.lower() for d in (exclude_domains or set())}
    domains: List[str] = []
    seen = set()
    for url in extract_urls_from_text(text):
        dom = extract_domain(url)
        if not dom or dom in excluded or dom in seen:
            continue
        seen.add(dom)
        domains.append(dom)
    return domains


def is_shortlink_domain(domain: str) -> bool:
    """Check if a domain is a known shortlink or unverified redirect aggregator."""
    dom = (domain or "").lower().strip()
    if dom.startswith("www."):
        dom = dom[4:]
    return dom in SUSPICIOUS_SHORTLINK_DOMAINS


def is_shortlink_url(url: str) -> bool:
    """Check if a URL points to a suspicious shortlink domain."""
    return is_shortlink_domain(extract_domain(url))


def normalize_text_key(text: str) -> str:
    """Normalize text to lowercase alphanumeric/CJK tokens for stable comparison."""
    if not text:
        return ""
    lowered = text.strip().lower()
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", " ", lowered)
    return re.sub(r"\s+", " ", cleaned).strip()


normalize_title = normalize_text_key


def build_offer_fingerprint(platform: str, offer_core: str, expire_hint: str = "unknown") -> str:
    """Build deterministic SHA-256 fingerprint from (platform, offer_core, expire_hint)."""
    p = normalize_text_key(platform) or "generic"
    o = normalize_text_key(offer_core)
    e = normalize_text_key(expire_hint) or "unknown"
    if not o:
        return ""
    raw = f"{p}|{o}|{e}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class BaseStateStore(ABC):
    """Abstract interface for deduplication state backends."""

    @abstractmethod
    def is_seen(
        self,
        url: Optional[str] = None,
        title: Optional[str] = None,
        fingerprint: Optional[str] = None,
    ) -> bool:
        """Return True if canonical_url, title, or offer fingerprint already exists."""

    @abstractmethod
    def mark_seen(
        self,
        url: Optional[str] = None,
        title: Optional[str] = None,
        extra_title: Optional[str] = None,
        fingerprint: Optional[str] = None,
        meta: Optional[Dict[str, str]] = None,
        timestamp: Optional[datetime] = None,
    ) -> None:
        """Record URL, titles, and offer fingerprint as seen."""

    @abstractmethod
    def prune(self, now: Optional[datetime] = None) -> int:
        """Remove entries older than retention window."""

    @abstractmethod
    def save(self) -> None:
        """Persist state changes."""


class JsonStateStore(BaseStateStore):
    """JSON file state store (GitHub Actions friendly)."""

    def __init__(self, path: str | Path, retention_days: int = 90) -> None:
        self.path = Path(path)
        self.retention_days = max(1, retention_days)
        self.urls: Dict[str, str] = {}
        self.fingerprints: Dict[str, str] = {}
        self.titles: Dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.urls = dict(data.get("urls", {}))
                self.fingerprints = dict(data.get("fingerprints", {}))
                self.titles = dict(data.get("titles", {}))
        except Exception as exc:
            logger.warning("[Dedup:JSON] Failed to load %s: %s", self.path, exc)

    def is_seen(
        self,
        url: Optional[str] = None,
        title: Optional[str] = None,
        fingerprint: Optional[str] = None,
    ) -> bool:
        if url:
            c_url = canonicalize_url(url)
            if c_url and c_url in self.urls:
                return True
        if fingerprint and fingerprint in self.fingerprints:
            return True
        if title:
            nt = normalize_text_key(title)
            if nt and nt in self.titles:
                return True
        return False

    def mark_seen(
        self,
        url: Optional[str] = None,
        title: Optional[str] = None,
        extra_title: Optional[str] = None,
        fingerprint: Optional[str] = None,
        meta: Optional[Dict[str, str]] = None,
        timestamp: Optional[datetime] = None,
    ) -> None:
        ts = (timestamp or datetime.now(timezone.utc)).isoformat()
        if url:
            c_url = canonicalize_url(url)
            if c_url:
                self.urls[c_url] = ts
        if fingerprint:
            self.fingerprints[fingerprint] = ts
        for t in (title, extra_title):
            if t:
                nt = normalize_text_key(t)
                if nt:
                    self.titles[nt] = ts

    def prune(self, now: Optional[datetime] = None) -> int:
        cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=self.retention_days)
        removed = 0
        for mapping in (self.urls, self.fingerprints, self.titles):
            expired = []
            for key, raw_ts in mapping.items():
                try:
                    dt = datetime.fromisoformat(raw_ts)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if dt < cutoff:
                        expired.append(key)
                except ValueError:
                    continue
            for key in expired:
                del mapping[key]
                removed += 1
        return removed

    def save(self) -> None:
        self.prune()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 2,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "urls": dict(sorted(self.urls.items())),
            "fingerprints": dict(sorted(self.fingerprints.items())),
            "titles": dict(sorted(self.titles.items())),
        }
        tmp_path = self.path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp_path.replace(self.path)


class SqliteStateStore(BaseStateStore):
    """SQLite state store for higher-volume deduplication and structured auditing."""

    def __init__(self, path: str | Path, retention_days: int = 90) -> None:
        self.path = Path(path)
        self.retention_days = max(1, retention_days)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> closing[sqlite3.Connection]:
        return closing(sqlite3.connect(self.path))

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_entries (
                    kind TEXT NOT NULL,
                    key TEXT NOT NULL,
                    seen_at TEXT NOT NULL,
                    meta_json TEXT,
                    PRIMARY KEY (kind, key)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_seen_at ON seen_entries (seen_at)")
            conn.commit()

    def is_seen(
        self,
        url: Optional[str] = None,
        title: Optional[str] = None,
        fingerprint: Optional[str] = None,
    ) -> bool:
        checks: List[Tuple[str, str]] = []
        if url:
            c_url = canonicalize_url(url)
            if c_url:
                checks.append(("url", c_url))
        if fingerprint:
            checks.append(("fingerprint", fingerprint))
        if title:
            nt = normalize_text_key(title)
            if nt:
                checks.append(("title", nt))

        if not checks:
            return False

        with self._connect() as conn:
            for kind, key in checks:
                cur = conn.execute(
                    "SELECT 1 FROM seen_entries WHERE kind = ? AND key = ? LIMIT 1",
                    (kind, key),
                )
                if cur.fetchone() is not None:
                    return True
        return False

    def mark_seen(
        self,
        url: Optional[str] = None,
        title: Optional[str] = None,
        extra_title: Optional[str] = None,
        fingerprint: Optional[str] = None,
        meta: Optional[Dict[str, str]] = None,
        timestamp: Optional[datetime] = None,
    ) -> None:
        ts = (timestamp or datetime.now(timezone.utc)).isoformat()
        meta_json = json.dumps(meta or {}, ensure_ascii=False)
        rows: List[Tuple[str, str, str, str]] = []

        if url:
            c_url = canonicalize_url(url)
            if c_url:
                rows.append(("url", c_url, ts, meta_json))
        if fingerprint:
            rows.append(("fingerprint", fingerprint, ts, meta_json))
        for t in (title, extra_title):
            if t:
                nt = normalize_text_key(t)
                if nt:
                    rows.append(("title", nt, ts, meta_json))

        if not rows:
            return

        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO seen_entries (kind, key, seen_at, meta_json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(kind, key) DO UPDATE SET
                    seen_at = excluded.seen_at,
                    meta_json = excluded.meta_json
                """,
                rows,
            )
            conn.commit()

    def prune(self, now: Optional[datetime] = None) -> int:
        cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=self.retention_days)).isoformat()
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM seen_entries WHERE seen_at < ?", (cutoff,))
            conn.commit()
            return int(cur.rowcount or 0)

    def save(self) -> None:
        self.prune()


def create_state_store(
    backend: str = "json",
    json_path: str | Path = "data/seen_deals.json",
    sqlite_path: str | Path = "data/deals_state.db",
    retention_days: int = 90,
) -> BaseStateStore:
    """Factory creating either a JSON or SQLite deduplication store."""
    if backend.strip().lower() == "sqlite":
        return SqliteStateStore(path=sqlite_path, retention_days=retention_days)
    return JsonStateStore(path=json_path, retention_days=retention_days)
