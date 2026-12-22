"""Main orchestration entrypoint supporting fast sources, heavy Playwright snapshots, or both."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from typing import Callable, List, Tuple

from pipeline.config import Settings
from pipeline.dedup import (
    BaseStateStore,
    build_offer_fingerprint,
    canonicalize_url,
    create_state_store,
    normalize_text_key,
)
from pipeline.notifier import format_deals_markdown, send_telegram, send_webhook
from pipeline.schema import RawSignal, VerifiedDeal
from pipeline.verifier import DealVerifier
from sources import (
    collect_official_page_signals,
    collect_rss_signals,
    collect_search_signals,
    collect_tiktok_signals,
    collect_x_signals,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger("daily_deals")


def _safe_collect(source_label: str, fn: Callable[[], List[RawSignal]]) -> Tuple[List[RawSignal], bool]:
    """Run a single collector with full exception isolation so one failure never blocks others."""
    start = time.monotonic()
    try:
        items = fn()
        elapsed = time.monotonic() - start
        logger.info("[Collector:%s] Completed in %.1fs -> %d raw signal(s).", source_label, elapsed, len(items))
        return items, True
    except Exception as exc:
        elapsed = time.monotonic() - start
        logger.error("[Collector:%s] Failed after %.1fs (continuing other sources): %s", source_label, elapsed, exc)
        return [], False


def _pre_deduplicate_signals(signals: List[RawSignal], state_store: BaseStateStore) -> List[RawSignal]:
    """Filter out already-seen URLs/titles before calling Gemini (saving tokens)."""
    batch_urls = set()
    batch_titles = set()
    fresh: List[RawSignal] = []

    for sig in signals:
        c_url = sig.canonical_url or canonicalize_url(sig.url)
        sig.canonical_url = c_url
        nt = normalize_text_key(sig.title)

        # 官方页面 Diff 的 URL 是固定的定价页/活动页，不按静态 URL 拦截，留待后续按 (platform, offer_core, expire_hint) 指纹去重
        if sig.platform != "official_page":
            if state_store.is_seen(url=c_url, title=sig.title):
                continue
            if (c_url and c_url in batch_urls) or (nt and nt in batch_titles):
                continue
        else:
            if c_url and c_url in batch_urls:
                continue

        if c_url:
            batch_urls.add(c_url)
        if nt:
            batch_titles.add(nt)
        fresh.append(sig)

    return fresh


def _filter_unseen_verified_deals(deals: List[VerifiedDeal], state_store: BaseStateStore) -> List[VerifiedDeal]:
    """Apply canonical_url + (platform, offer_core, expire_hint) fingerprint deduplication."""
    fresh: List[VerifiedDeal] = []
    for deal in deals:
        fp = build_offer_fingerprint(deal.platform, deal.offer_core or deal.title, deal.expire_hint)
        if deal.platform == "official_page":
            if state_store.is_seen(fingerprint=fp, title=deal.title):
                logger.info("[Dedup] Skipping previously pushed official-page offer: %s", deal.title)
                continue
        else:
            if state_store.is_seen(url=deal.url, title=deal.title, fingerprint=fp):
                logger.info("[Dedup] Skipping previously pushed deal: %s", deal.title)
                continue
            if deal.source_title and state_store.is_seen(title=deal.source_title):
                logger.info("[Dedup] Skipping previously pushed source title: %s", deal.source_title)
                continue
        fresh.append(deal)
    return fresh


def run_pipeline(
    mode: str = "all",
    dry_run: bool = False,
    lookback_hours: int | None = None,
    save_state: bool = True,
) -> int:
    """Execute the configured monitoring pipeline ('fast', 'heavy', or 'all')."""
    settings = Settings()
    hours = lookback_hours if lookback_hours is not None else settings.lookback_hours

    if not settings.gemini_api_key:
        logger.warning(
            "GEMINI_API_KEY is not set; collection can still run (e.g. baseline snapshots), "
            "but verification will fail if candidates are found."
        )

    state_store = create_state_store(
        backend=settings.state_backend,
        json_path=settings.seen_db_path,
        sqlite_path=settings.sqlite_db_path,
        retention_days=settings.seen_retention_days,
    )

    raw_signals: List[RawSignal] = []
    run_fast = mode in {"fast", "all"}
    run_heavy = mode in {"heavy", "all"}

    if run_fast:
        if settings.enable_rss:
            items, _ = _safe_collect(
                "RSS",
                lambda: collect_rss_signals(vendors=settings.all_vendors, lookback_hours=hours),
            )
            raw_signals.extend(items)

        if settings.enable_tavily or settings.enable_ddg:
            items, _ = _safe_collect(
                "SearchAPI",
                lambda: collect_search_signals(
                    queries=settings.search_queries,
                    tavily_api_key=settings.tavily_api_key,
                    enable_tavily=settings.enable_tavily,
                    enable_ddg=settings.enable_ddg,
                    lookback_hours=hours,
                ),
            )
            raw_signals.extend(items)

        if settings.enable_x:
            items, _ = _safe_collect(
                "X/Twitter",
                lambda: collect_x_signals(
                    accounts=settings.all_x_accounts,
                    lookback_hours=hours,
                    bearer_token=settings.x_bearer_token,
                    rsshub_base_url=settings.x_rsshub_base_url,
                    tavily_api_key=settings.tavily_api_key,
                ),
            )
            raw_signals.extend(items)

        if settings.enable_tiktok:
            items, _ = _safe_collect(
                "TikTok",
                lambda: collect_tiktok_signals(
                    lookback_hours=hours,
                    api_endpoint=settings.tiktok_api_endpoint,
                    api_key=settings.tiktok_api_key,
                    apify_token=settings.apify_api_token,
                    apify_actor=settings.apify_tiktok_actor,
                    tavily_api_key=settings.tavily_api_key,
                ),
            )
            raw_signals.extend(items)

    if run_heavy and settings.enable_official_pages:
        items, _ = _safe_collect(
            "OfficialPages",
            lambda: collect_official_page_signals(
                config_path=settings.official_pages_config,
                snapshots_dir=settings.snapshots_dir,
                timeout_ms=settings.playwright_timeout_ms,
                allow_http_fallback=settings.official_pages_allow_http_fallback,
                skip_initial_baseline=settings.official_pages_skip_initial_baseline,
                save_snapshots=not dry_run,
            ),
        )
        raw_signals.extend(items)

    fresh_signals = _pre_deduplicate_signals(raw_signals, state_store)
    logger.info(
        "[Pipeline:%s] Collected %d raw signal(s) -> %d fresh candidate(s) for Gemini verification.",
        mode,
        len(raw_signals),
        len(fresh_signals),
    )

    verified_deals: List[VerifiedDeal] = []
    if fresh_signals:
        if not settings.gemini_api_key:
            logger.error("Missing GEMINI_API_KEY. Please configure it in .env or GitHub Secrets.")
            return 1
        verifier = DealVerifier(api_key=settings.gemini_api_key, model=settings.gemini_model)
        reviewed = verifier.verify(fresh_signals)
        verified_deals = _filter_unseen_verified_deals(reviewed, state_store)

    tag_map = {"fast": "快速情报源", "heavy": "官方页快照", "all": "全量监控"}
    tag = tag_map.get(mode, mode)
    markdown_preview = format_deals_markdown(verified_deals, tag=tag)
    print("\n" + "=" * 64)
    print(markdown_preview)
    print("=" * 64 + "\n")

    if dry_run:
        logger.info("Dry-run mode enabled: skipping push notifications and state DB updates.")
        return 0

    should_notify = bool(verified_deals) or settings.notify_when_empty
    if not should_notify:
        logger.info("No new verified deals found and NOTIFY_WHEN_EMPTY=false; skipping notification.")
        return 0

    has_telegram = bool(settings.telegram_bot_token and settings.telegram_chat_id)
    has_webhook = bool(settings.webhook_url)

    if not has_telegram and not has_webhook:
        logger.warning(
            "No notification channel configured (set TELEGRAM_BOT_TOKEN+TELEGRAM_CHAT_ID or WEBHOOK_URL). "
            "Skipping push notification."
        )
        return 0

    notify_ok = False
    if has_telegram and send_telegram(settings.telegram_bot_token, settings.telegram_chat_id, verified_deals, tag=tag):
        notify_ok = True
    if has_webhook and send_webhook(
        settings.webhook_url,
        verified_deals,
        webhook_type=settings.webhook_type,
        tag=tag,
        dingtalk_secret=settings.dingtalk_secret,
    ):
        notify_ok = True

    if not notify_ok:
        logger.error("All configured notification channels failed; preserving state without marking seen.")
        return 1

    if save_state and verified_deals:
        for deal in verified_deals:
            fp = build_offer_fingerprint(deal.platform, deal.offer_core or deal.title, deal.expire_hint)
            state_store.mark_seen(
                url=None if deal.platform == "official_page" else deal.url,
                title=deal.title,
                extra_title=deal.source_title,
                fingerprint=fp,
                meta={
                    "vendor": deal.vendor,
                    "platform": deal.platform,
                    "source_tier": deal.source_tier,
                    "deadline": deal.deadline,
                },
            )
        state_store.save()
        logger.info("Recorded %d verified deal(s) into state store (%s).", len(verified_deals), settings.state_backend)

    return 0


def parse_args(argv: List[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Daily AI & SaaS Deals Monitor")
    parser.add_argument(
        "--mode",
        choices=["all", "fast", "heavy"],
        default="all",
        help="Select source group: 'fast' (RSS/Search/X/TikTok), 'heavy' (Playwright Official Pages), or 'all'.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run collection and Gemini verification without sending notifications or modifying state/snapshots.",
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=None,
        help="Override LOOKBACK_HOURS window (e.g. --hours 48).",
    )
    parser.add_argument(
        "--no-save",
        action="store_true",
        help="Push notifications without updating deduplication state store.",
    )
    return parser.parse_args(argv)


def main() -> None:
    args = parse_args()
    code = run_pipeline(
        mode=args.mode,
        dry_run=args.dry_run,
        lookback_hours=args.hours,
        save_state=not args.no_save,
    )
    sys.exit(code)


if __name__ == "__main__":
    main()
