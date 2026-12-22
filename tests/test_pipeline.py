"""Unit tests covering deduplication, X/TikTok/OfficialPage collectors, Gemini verifier, and notifiers."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from pipeline.dedup import (
    JsonStateStore,
    SqliteStateStore,
    build_offer_fingerprint,
    canonicalize_url,
    is_shortlink_url,
)
from pipeline.notifier import (
    _build_webhook_payload,
    _detect_webhook_type,
    _sign_dingtalk_url,
    format_deals_markdown,
    format_deals_telegram_chunks,
)
from pipeline.schema import RawSignal, VerificationBatchResponse, VerifiedDeal
from pipeline.verifier import DealVerifier, is_deal_expired
from sources.official_pages import (
    analyze_snapshot_diff,
    clean_html_to_text,
    load_official_pages_config,
)
from sources.tiktok_monitor import assess_tiktok_risk, extract_pinned_comment_hint
from sources.x_monitor import _fetch_via_x_api_v2


class TestDedupAndCanonicalUrl(unittest.TestCase):
    def test_canonicalize_url_strips_utm_and_unifies_x_domain(self) -> None:
        a = "https://www.twitter.com/OpenAI/status/12345/?utm_source=share&s=20&t=abc#frag"
        b = "https://x.com/OpenAI/status/12345?fbclid=999"
        self.assertEqual(canonicalize_url(a), canonicalize_url(b))
        self.assertEqual(canonicalize_url(a), "https://x.com/OpenAI/status/12345")

    def test_offer_fingerprint_stability(self) -> None:
        fp1 = build_offer_fingerprint("official_page", "AWS Activate $1,000 Credits!", "2026-12-31")
        fp2 = build_offer_fingerprint("OFFICIAL_PAGE", "aws activate 1 000 credits", "2026-12-31")
        fp3 = build_offer_fingerprint("official_page", "AWS Activate $1,000 Credits!", "2027-06-30")
        self.assertEqual(fp1, fp2)
        self.assertNotEqual(fp1, fp3)

    def test_json_and_sqlite_state_stores(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            now = datetime.now(timezone.utc)
            expired = now - timedelta(days=120)
            fp = build_offer_fingerprint("x", "notion 6 months free", "2026-12-31")

            for store in (
                JsonStateStore(Path(tmpdir) / "seen.json", retention_days=90),
                SqliteStateStore(Path(tmpdir) / "state.db", retention_days=90),
            ):
                store.mark_seen(url="https://example.com/old", title="Old", timestamp=expired)
                store.mark_seen(
                    url="https://www.example.com/deal?utm_medium=social",
                    title="Notion 联名优惠",
                    fingerprint=fp,
                    timestamp=now,
                )
                store.save()

                self.assertFalse(store.is_seen(url="https://example.com/old"))
                self.assertTrue(store.is_seen(url="https://example.com/deal"))
                self.assertTrue(store.is_seen(fingerprint=fp))

    def test_shortlink_detection(self) -> None:
        self.assertTrue(is_shortlink_url("https://bit.ly/free-openai-code"))
        self.assertTrue(is_shortlink_url("https://linktr.ee/aidiscounts"))
        self.assertFalse(is_shortlink_url("https://openai.com/api/pricing"))


class TestXAndTikTokMonitors(unittest.TestCase):
    @patch("sources.x_monitor.requests.get")
    def test_x_api_v2_outputs_required_fields(self, mock_get: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {
            "data": [
                {
                    "id": "987654321",
                    "author_id": "42",
                    "text": "Apply for $500 API credits for startups! https://t.co/xyz",
                    "created_at": "2026-12-22T01:00:00Z",
                    "entities": {"urls": [{"expanded_url": "https://openai.com/startups"}]},
                }
            ],
            "includes": {"users": [{"id": "42", "username": "OpenAI"}]},
        }
        mock_get.return_value = mock_resp

        posts = _fetch_via_x_api_v2(accounts=["OpenAI"], keywords=["credits"], bearer_token="tok")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].author, "@OpenAI")
        self.assertEqual(posts[0].url, "https://x.com/OpenAI/status/987654321")
        self.assertEqual(posts[0].created_at, "2026-12-22T01:00:00Z")
        self.assertIn("https://openai.com/startups", posts[0].text)

    def test_tiktok_pinned_comment_and_risk_tagging(self) -> None:
        desc = "Get 3 months free Notion Plus! Check pinned comment for promo code: NOTION2026 and link in bio https://bit.ly/ntn-deal"
        hint = extract_pinned_comment_hint(desc, explicit_comments=["Pinned: use code NOTION2026 at checkout"])
        self.assertIn("NOTION2026", hint)

        status, flags = assess_tiktok_risk(desc, hint, external_domains=["bit.ly"])
        self.assertEqual(status, "high_risk")
        self.assertTrue(any(f.startswith("suspicious_shortlink:") for f in flags))
        self.assertIn("unverified_promo_code", flags)


class TestOfficialPagesSnapshot(unittest.TestCase):
    def test_yaml_config_loads(self) -> None:
        cfg_path = Path(__file__).resolve().parent.parent / "config" / "official_pages.yaml"
        pages = load_official_pages_config(cfg_path)
        self.assertGreaterEqual(len(pages), 5)

    def test_clean_html_strips_nav_footer_and_keeps_promo_banner(self) -> None:
        sample_html = """
        <html><body>
            <header>
                <div class="promo-banner">Limited-time offer: $500 free API credits until 2026-12-31!</div>
                <nav><a href="/docs">Docs</a><a href="/login">Login</a></nav>
            </header>
            <main>
                <h1>Pricing</h1>
                <p>Pro plan: $20/month</p>
            </main>
            <div id="cookie-consent">Accept cookies</div>
            <footer>Copyright 2026 Example Inc.</footer>
        </body></html>
        """
        cleaned = clean_html_to_text(sample_html)
        self.assertIn("[BANNER] Limited-time offer: $500 free API credits until 2026-12-31!", cleaned)
        self.assertIn("Pro plan: $20/month", cleaned)
        self.assertNotIn("Accept cookies", cleaned)
        self.assertNotIn("Copyright 2026", cleaned)

    def test_snapshot_diff_triggers_only_on_deal_changes(self) -> None:
        old_text = "Pricing\nPro plan: $20/month\nContact sales for enterprise."
        cosmetic_text = "Pricing\nPro plan: $20/month\nReach out to sales for enterprise."
        promo_text = "Pricing\nPro plan: $10/month (50% off limited time offer until 2026-12-31)\nContact sales for enterprise."

        cosmetic_diff = analyze_snapshot_diff(old_text, cosmetic_text)
        self.assertTrue(cosmetic_diff.changed)
        self.assertFalse(cosmetic_diff.triggered)

        promo_diff = analyze_snapshot_diff(old_text, promo_text)
        self.assertTrue(promo_diff.triggered)
        self.assertIn("price", promo_diff.trigger_categories)
        self.assertIn("deadline", promo_diff.trigger_categories)


class TestVerifierAndNotifier(unittest.TestCase):
    def test_expired_deadline_detection(self) -> None:
        ref = date(2026, 12, 22)
        self.assertTrue(is_deal_expired("2026-12-01", today=ref))
        self.assertFalse(is_deal_expired("2026-12-31", today=ref))
        self.assertFalse(is_deal_expired("未明确（建议尽快查看）", today=ref))

    @patch("pipeline.verifier.genai.Client")
    def test_verifier_blocks_expired_and_shortlink_deals(self, mock_client_cls: MagicMock) -> None:
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client

        active_official = VerifiedDeal(
            is_active_deal=True,
            discount_or_credit="最高 $5,000 Cloudflare 初创抵用金",
            deadline="2027-01-31",
            source_tier="official",
            risk_note="",
            title="Cloudflare 初创扶持抵用金",
            vendor="Cloudflare",
            eligibility="成立未满 5 年初创团队",
            url="https://www.cloudflare.com/forstartups/",
            platform="official_page",
            offer_core="cloudflare 5000 startup credits",
            expire_hint="2027-01-31",
        )
        expired_deal = VerifiedDeal(
            is_active_deal=True,
            discount_or_credit="历史 5 折优惠",
            deadline="2025-11-30",
            source_tier="press_release",
            risk_note="",
            title="已过期的活动",
            vendor="Notion",
            eligibility="新用户",
            url="https://example.com/expired",
            platform="rss",
            offer_core="notion old promo",
            expire_hint="2025-11-30",
        )
        shortlink_deal = VerifiedDeal(
            is_active_deal=True,
            discount_or_credit="疑似兑换码 3 个月免费",
            deadline="未明确",
            source_tier="unverified",
            risk_note="需核验",
            title="可疑短链活动",
            vendor="OpenAI",
            eligibility="未知",
            url="https://bit.ly/fake-openai-promo",
            platform="tiktok",
            offer_core="openai shortlink promo",
            expire_hint="unknown",
        )

        mock_resp = MagicMock()
        mock_resp.parsed = VerificationBatchResponse(items=[active_official, expired_deal, shortlink_deal])
        mock_client.models.generate_content.return_value = mock_resp

        signals = [
            RawSignal(
                platform="official_page",
                source_name="Official:cloudflare-startups",
                title="Cloudflare Startups",
                text="Up to $5,000 credits",
                url="https://www.cloudflare.com/forstartups/",
            ),
            RawSignal(
                platform="rss",
                source_name="RSS:PRNewswire",
                title="Old Notion Deal",
                text="Expired promo",
                url="https://example.com/expired",
            ),
            RawSignal(
                platform="tiktok",
                source_name="TikTok:@promo",
                title="Free OpenAI code",
                text="Click bit.ly/fake-openai-promo",
                url="https://bit.ly/fake-openai-promo",
                external_domains=["bit.ly"],
                verification_status="high_risk",
            ),
        ]

        verifier = DealVerifier(api_key="test-key")
        approved = verifier.verify(signals)
        self.assertEqual(len(approved), 1)
        self.assertEqual(approved[0].vendor, "Cloudflare")

    def test_notifier_formats_source_tier_and_risk_note(self) -> None:
        deal = VerifiedDeal(
            is_active_deal=True,
            discount_or_credit="首年 5 折 + 联名抵用金",
            deadline="2026-12-31",
            source_tier="community_ugc",
            risk_note="社区分享，请核对官方活动页",
            title="HubSpot <Pro> 优惠",
            vendor="HubSpot",
            eligibility="新客初创团队",
            url="https://example.com/hubspot?a=1&b=2",
        )
        chunks = format_deals_telegram_chunks([deal], date_str="2026-12-22", tag="快速情报源")
        self.assertEqual(len(chunks), 1)
        self.assertIn("&lt;Pro&gt;", chunks[0])
        self.assertIn("社区情报", chunks[0])
        self.assertIn("社区分享，请核对官方活动页", chunks[0])

        md = format_deals_markdown([deal], date_str="2026-12-22")
        self.assertEqual(_detect_webhook_type("https://open.feishu.cn/open-apis/bot/v2/hook/x", "auto"), "feishu")
        self.assertEqual(_detect_webhook_type("https://oapi.dingtalk.com/robot/send?access_token=abc", "auto"), "dingtalk")
        signed = _sign_dingtalk_url(
            "https://oapi.dingtalk.com/robot/send?access_token=abc",
            "SECtestsecret",
            timestamp_ms=1700000000000,
        )
        self.assertIn("timestamp=1700000000000&sign=", signed)
        payload = _build_webhook_payload("generic", md, [deal], "2026-12-22")
        self.assertEqual(payload["count"], 1)
        self.assertEqual(json.loads(json.dumps(payload))["deals"][0]["source_tier"], "community_ugc")


if __name__ == "__main__":
    unittest.main()
