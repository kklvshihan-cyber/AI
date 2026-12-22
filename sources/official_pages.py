"""Official pages snapshot monitor using Playwright + BeautifulSoup + semantic Diff.

Reads YAML target list (config/official_pages.yaml), renders pages with Playwright,
strips navigation/footer/script/cookie noise, diffs against snapshots/<id>.txt,
and triggers ONLY when price, credits, promo banners, or deadlines change.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests
import yaml
from bs4 import BeautifulSoup, Tag

from pipeline.dedup import canonicalize_url
from pipeline.schema import RawSignal

logger = logging.getLogger(__name__)

# 默认剥离的导航、页脚、脚本、侧边栏与 Cookie 弹窗选择器
DEFAULT_NOISE_SELECTORS = [
    "script",
    "style",
    "noscript",
    "svg",
    "iframe",
    "canvas",
    "nav",
    "footer",
    "aside",
    "[role='navigation']",
    "[role='contentinfo']",
    "[role='complementary']",
    "[aria-label*='cookie' i]",
    "[id*='cookie' i]",
    "[class*='cookie' i]",
    "[id*='consent' i]",
    "[class*='consent' i]",
    "[class*='breadcrumb' i]",
    "[class*='site-footer' i]",
    "[class*='site-nav' i]",
    "[class*='navbar' i]",
]

# 促销横幅选择器（即使位于 <header> 内也优先保留）
PROMO_BANNER_SELECTORS = [
    "[class*='promo' i]",
    "[class*='announcement' i]",
    "[class*='banner' i]",
    "[data-testid*='banner' i]",
    "[data-testid*='promo' i]",
]

# 实质性优惠变更触发正则（四类：价格、抵用金、促销横幅、截止时间）
PRICE_CHANGE_RE = re.compile(
    r"(?:[$€£¥]\s?\d[\d,]*(?:\.\d+)?|\d+\s?%\s?off|/\s?(?:mo|month|yr|year|seat|user)\b|per\s+(?:month|year|million|1m\s+tokens)|save\s+[$€£¥]?\d+)",
    re.IGNORECASE,
)
CREDITS_CHANGE_RE = re.compile(
    r"\b(?:credit|credits|grant|grants|voucher|activate|startup\s+program|free\s+credits?|subsidy)\b|抵用金|补贴|免费额度",
    re.IGNORECASE,
)
PROMO_BANNER_RE = re.compile(
    r"\b(?:promo|promotion|bundle|discount|limited[\s-]time|special\s+offer|bogo|buy\s+one\s+get\s+one|free\s+month|free\s+months|free\s+year|coupon|partner\s+offer|perk|perks)\b|限时|优惠|联名|买一送一|折扣",
    re.IGNORECASE,
)
DEADLINE_CHANGE_RE = re.compile(
    r"(?:\b(?:ends?|expires?|until|valid\s+through|deadline|offer\s+ends?|before)\b|\b20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}\b|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2}(?:,?\s+20\d{2})?\b|截止)",
    re.IGNORECASE,
)


@dataclass
class OfficialPageConfig:
    """Single official page target loaded from YAML."""

    id: str
    vendor: str
    name: str
    url: str
    category: str = "pricing"
    use_playwright: bool = True
    wait_for_selector: Optional[str] = None
    focus_selectors: List[str] = field(default_factory=list)
    remove_selectors: List[str] = field(default_factory=list)


@dataclass
class SnapshotDiffResult:
    """Result of comparing current cleaned text with historical snapshot."""

    changed: bool
    triggered: bool
    is_initial_baseline: bool
    trigger_categories: List[str] = field(default_factory=list)
    added_lines: List[str] = field(default_factory=list)
    removed_lines: List[str] = field(default_factory=list)
    diff_excerpt: str = ""


def load_official_pages_config(config_path: str | Path) -> List[OfficialPageConfig]:
    """Load official page definitions from YAML."""
    path = Path(config_path)
    if not path.exists():
        logger.warning("[OfficialPages] Config file not found: %s", path)
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    pages: List[OfficialPageConfig] = []
    for entry in raw.get("pages", []) or []:
        if not isinstance(entry, dict) or not entry.get("id") or not entry.get("url"):
            continue
        pages.append(
            OfficialPageConfig(
                id=str(entry["id"]).strip(),
                vendor=str(entry.get("vendor", "Official")).strip(),
                name=str(entry.get("name", entry["id"])).strip(),
                url=str(entry["url"]).strip(),
                category=str(entry.get("category", "pricing")).strip(),
                use_playwright=bool(entry.get("use_playwright", True)),
                wait_for_selector=entry.get("wait_for_selector"),
                focus_selectors=list(entry.get("focus_selectors") or []),
                remove_selectors=list(entry.get("remove_selectors") or []),
            )
        )
    return pages


def clean_html_to_text(
    html_content: str,
    focus_selectors: Optional[Sequence[str]] = None,
    remove_selectors: Optional[Sequence[str]] = None,
) -> str:
    """Extract clean readable text while preserving promo banners and stripping nav/footer noise."""
    soup = BeautifulSoup(html_content or "", "html.parser")

    # 1. 先提取可能位于 header/顶部区域的促销横幅文本
    banner_lines: List[str] = []
    for sel in PROMO_BANNER_SELECTORS:
        for node in soup.select(sel):
            txt = re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()
            if 10 <= len(txt) <= 300 and PROMO_BANNER_RE.search(txt):
                if txt not in banner_lines:
                    banner_lines.append(f"[BANNER] {txt}")

    # 2. 剥离导航、页脚、脚本、Cookie 弹窗等噪音节点
    all_noise = list(DEFAULT_NOISE_SELECTORS) + list(remove_selectors or [])
    for sel in all_noise:
        for node in soup.select(sel):
            node.decompose()

    # 剥离不含促销横幅的普通 <header>
    for header in soup.find_all("header"):
        if isinstance(header, Tag):
            header_text = header.get_text(" ", strip=True)
            if not PROMO_BANNER_RE.search(header_text):
                header.decompose()

    # 3. 提取主体区域
    roots: List[Tag] = []
    if focus_selectors:
        for sel in focus_selectors:
            roots.extend(soup.select(sel))
    if not roots:
        main_node = soup.find("main") or soup.find("article") or soup.body or soup
        if isinstance(main_node, Tag):
            roots = [main_node]

    body_lines: List[str] = []
    seen_lines = set()
    for line in banner_lines:
        seen_lines.add(line)
        body_lines.append(line)

    for root in roots:
        raw_text = root.get_text("\n", strip=True)
        for line in raw_text.splitlines():
            normalized = re.sub(r"\s+", " ", line).strip()
            if len(normalized) < 3:
                continue
            if normalized in seen_lines:
                continue
            seen_lines.add(normalized)
            body_lines.append(normalized)

    return "\n".join(body_lines)


def classify_change_categories(changed_lines: Sequence[str]) -> List[str]:
    """Detect whether changed diff lines involve price, credits, promo banners, or deadlines."""
    categories: List[str] = []
    joined = "\n".join(changed_lines)
    if PRICE_CHANGE_RE.search(joined):
        categories.append("price")
    if CREDITS_CHANGE_RE.search(joined):
        categories.append("credits")
    if PROMO_BANNER_RE.search(joined):
        categories.append("promo_banner")
    if DEADLINE_CHANGE_RE.search(joined):
        categories.append("deadline")
    return categories


def analyze_snapshot_diff(
    previous_text: Optional[str],
    current_text: str,
    skip_initial_baseline: bool = True,
) -> SnapshotDiffResult:
    """Compare old vs new snapshot and trigger ONLY on price/credits/promo/deadline changes."""
    if previous_text is None:
        return SnapshotDiffResult(
            changed=True,
            triggered=not skip_initial_baseline,
            is_initial_baseline=True,
            trigger_categories=["initial_baseline"] if not skip_initial_baseline else [],
            diff_excerpt=current_text[:1200] if not skip_initial_baseline else "",
        )

    if previous_text == current_text:
        return SnapshotDiffResult(changed=False, triggered=False, is_initial_baseline=False)

    old_lines = previous_text.splitlines()
    new_lines = current_text.splitlines()
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile="previous",
            tofile="current",
            n=1,
            lineterm="",
        )
    )

    added: List[str] = []
    removed: List[str] = []
    for line in diff_lines:
        if line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
            continue
        if line.startswith("+"):
            added.append(line[1:].strip())
        elif line.startswith("-"):
            removed.append(line[1:].strip())

    meaningful_lines = [line for line in (added + removed) if line]
    categories = classify_change_categories(meaningful_lines)
    triggered = bool(categories)

    excerpt_lines: List[str] = []
    for line in diff_lines:
        if line.startswith(("+", "-", "@@")) and not line.startswith(("+++", "---")):
            excerpt_lines.append(line)
        if len(excerpt_lines) >= 40:
            break

    return SnapshotDiffResult(
        changed=True,
        triggered=triggered,
        is_initial_baseline=False,
        trigger_categories=categories,
        added_lines=added[:25],
        removed_lines=removed[:25],
        diff_excerpt="\n".join(excerpt_lines)[:1500],
    )


def _fetch_html_requests(url: str, timeout_sec: int = 20) -> str:
    resp = requests.get(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        },
        timeout=timeout_sec,
    )
    resp.raise_for_status()
    return resp.text


def _render_pages_with_playwright(
    pages: Sequence[OfficialPageConfig],
    timeout_ms: int = 25000,
) -> Dict[str, Tuple[Optional[str], Optional[str]]]:
    """Render target pages using a single shared headless Chromium instance with per-page isolation."""
    results: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
    from playwright.sync_api import sync_playwright  # type: ignore

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": 1366, "height": 900},
            locale="en-US",
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        # 屏蔽图片、字体、媒体资源，大幅提速并降低超时概率
        context.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in {"image", "media", "font"}
            else route.continue_(),
        )

        for cfg in pages:
            page = None
            try:
                page = context.new_page()
                page.set_default_timeout(timeout_ms)
                page.goto(cfg.url, wait_until="domcontentloaded", timeout=timeout_ms)
                if cfg.wait_for_selector:
                    page.wait_for_selector(cfg.wait_for_selector, timeout=min(10000, timeout_ms))
                else:
                    try:
                        page.wait_for_load_state("networkidle", timeout=min(8000, timeout_ms))
                    except Exception:
                        # 部分站点长连接不会 networkidle，等待短暂渲染即可
                        page.wait_for_timeout(1500)
                results[cfg.id] = (page.content(), None)
            except Exception as exc:
                logger.warning("[OfficialPages:Playwright] Failed %s (%s): %s", cfg.id, cfg.url, exc)
                results[cfg.id] = (None, str(exc))
            finally:
                if page is not None:
                    try:
                        page.close()
                    except Exception:
                        pass

        context.close()
        browser.close()

    return results


def collect_official_page_signals(
    config_path: str | Path = "config/official_pages.yaml",
    snapshots_dir: str | Path = "snapshots",
    timeout_ms: int = 25000,
    allow_http_fallback: bool = True,
    skip_initial_baseline: bool = True,
    save_snapshots: bool = True,
) -> List[RawSignal]:
    """Fetch official pages, diff against snapshots/, and emit RawSignals on meaningful changes."""
    pages = load_official_pages_config(config_path)
    if not pages:
        return []

    snap_dir = Path(snapshots_dir)
    snap_dir.mkdir(parents=True, exist_ok=True)

    pw_pages = [p for p in pages if p.use_playwright]
    rendered_html: Dict[str, Tuple[Optional[str], Optional[str]]] = {}

    if pw_pages:
        try:
            rendered_html.update(_render_pages_with_playwright(pw_pages, timeout_ms=timeout_ms))
        except ImportError:
            logger.warning("[OfficialPages] Playwright is not installed; will use HTTP fallback if allowed.")
        except Exception as exc:
            logger.error("[OfficialPages] Playwright session failed: %s", exc)

    signals: List[RawSignal] = []
    now_iso = datetime.now(timezone.utc).isoformat()

    for cfg in pages:
        html_content, err = rendered_html.get(cfg.id, (None, None))
        if html_content is None and (not cfg.use_playwright or allow_http_fallback):
            try:
                html_content = _fetch_html_requests(cfg.url, timeout_sec=max(10, timeout_ms // 1000))
                logger.info("[OfficialPages:HTTP] Fetched %s via HTTP fallback.", cfg.id)
            except Exception as http_exc:
                logger.warning("[OfficialPages] Both Playwright (%s) and HTTP failed for %s: %s", err, cfg.id, http_exc)
                continue

        if not html_content:
            continue

        cleaned_text = clean_html_to_text(
            html_content,
            focus_selectors=cfg.focus_selectors,
            remove_selectors=cfg.remove_selectors,
        )
        if not cleaned_text:
            logger.warning("[OfficialPages] Empty cleaned text for %s; skipping snapshot update.", cfg.id)
            continue

        snap_file = snap_dir / f"{cfg.id}.txt"
        meta_file = snap_dir / f"{cfg.id}.meta.json"
        previous_text = snap_file.read_text(encoding="utf-8") if snap_file.exists() else None

        diff_result = analyze_snapshot_diff(
            previous_text=previous_text,
            current_text=cleaned_text,
            skip_initial_baseline=skip_initial_baseline,
        )

        if save_snapshots and diff_result.changed:
            snap_file.write_text(cleaned_text + "\n", encoding="utf-8")
            meta_payload: Dict[str, Any] = {
                "id": cfg.id,
                "vendor": cfg.vendor,
                "name": cfg.name,
                "url": cfg.url,
                "updated_at": now_iso,
                "triggered": diff_result.triggered,
                "trigger_categories": diff_result.trigger_categories,
            }
            meta_file.write_text(json.dumps(meta_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        if diff_result.is_initial_baseline and skip_initial_baseline:
            logger.info("[OfficialPages] Initialized baseline snapshot for %s (%d lines).", cfg.id, len(cleaned_text.splitlines()))
            continue

        if not diff_result.triggered:
            logger.info("[OfficialPages] %s: no price/credits/promo/deadline changes detected.", cfg.id)
            continue

        cats_str = ", ".join(diff_result.trigger_categories)
        logger.info("[OfficialPages] TRIGGERED %s (%s): categories=[%s]", cfg.id, cfg.vendor, cats_str)

        summary_text = (
            f"官方页面变更监控命中：{cfg.name} ({cfg.vendor})\n"
            f"触发变更维度：{cats_str}\n"
            f"页面 Diff 摘要：\n{diff_result.diff_excerpt}"
        )
        signals.append(
            RawSignal(
                platform="official_page",
                source_name=f"Official:{cfg.id}",
                title=f"[{cfg.vendor}] 官方页面优惠/定价变动：{cfg.name}",
                text=summary_text,
                url=cfg.url,
                canonical_url=canonicalize_url(cfg.url),
                author=cfg.vendor,
                created_at=now_iso,
                matched_vendors=[cfg.vendor],
                verification_status="normal",
                extra={
                    "page_id": cfg.id,
                    "category": cfg.category,
                    "trigger_categories": diff_result.trigger_categories,
                },
            )
        )

    return signals
