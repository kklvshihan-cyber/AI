"""Gemini structured verifier that screens deals, blocks expired offers and suspicious shortlinks."""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, List, Optional, Sequence, Tuple

from google import genai
from google.genai import types

from pipeline.dedup import (
    build_offer_fingerprint,
    canonicalize_url,
    is_shortlink_domain,
    is_shortlink_url,
    normalize_text_key,
)
from pipeline.schema import RawSignal, VerificationBatchResponse, VerifiedDeal

logger = logging.getLogger(__name__)

ISO_DATE_RE = re.compile(r"\b(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})\b")

SYSTEM_INSTRUCTION = """你是一位资深的 AI/SaaS 优惠情报审查与风控专家。你需要审核来自 RSS、搜索引擎、X/Twitter、TikTok 以及官方页面 Diff 快照的候选情报，输出严格结构化的 JSON 审查结论。

请严格遵守以下规则：
1. 【真实有效优惠判定 (is_active_deal=true)】：
   - 明确的价格折扣、促销码（promo/coupon）、限时降价
   - 联名套餐（bundle / partner perks，例如订 A 送 B、AI 工具组合套餐）
   - 免费抵用金 / 补贴额度（API credits、cloud credits、startup grants、voucher）
   - 买一送一（BOGO / buy one get one）
   - 限时免费或免费升级付费套餐（limited-time free / free months）
2. 【必须明确拦截 (is_active_deal=false，并在 risk_note 说明拦截原因)】：
   - 已过期的历史活动（对照当前日期判断，截止日期早于今日的一律拦截！）
   - 指向可疑短链（如 bit.ly、tinyurl.com、linktr.ee 等）且缺少官方来源佐证的引流帖/兑换码帖
   - 明显诈骗、灰产合租/拼车、诱导加群私聊领取的非官方活动
   - 纯产品发布、模型更新、融资并购、教程评测、招聘、常规永久免费层（无新增限时福利）
3. 【信息源分级 (source_tier)】：
   - `official`：官方页面快照 Diff 或厂商官方账号（如 @OpenAI、@awscloud、@NotionHQ）直接发布
   - `press_release`：Business Wire / PR Newswire 等正规通稿
   - `verified_partner`：知名合作平台/孵化器/官方认证联名活动（如 AppSumo 官方、云厂商合作计划）
   - `community_ugc`：Reddit / 普通 X 用户 / 社区分享（未见官方页面确认）
   - `unverified`：TikTok 搬运/带货视频、含待核验兑换码或第三方外链的内容
4. 【风控标注 (risk_note)】：
   - 对 TikTok / 社区 UGC 渠道的优惠，即使判定有效，也必须在 `risk_note` 中提示“社区/短视频渠道，建议核对官方条款与兑换码有效性”。
   - 若存在外链域名风险、仅限新客/学生/初创公司或需绑定信用卡，须简明写清。
5. 【严格输出规范】：
   - 展示字段全部使用**简体中文**（专有名词如 OpenAI、Google Gemini、AWS、Notion、HubSpot、Cloudflare 保留英文）。
   - `url` 必须**原样复制**输入候选条目中的 `url`，严禁编造或改写。
   - `offer_core` 用简短英文小写概括核心优惠（例如 `notion plus 6 months startup credits`），`expire_hint` 填 `YYYY-MM-DD`、`YYYY-MM` 或 `unknown`，用于跨渠道去重指纹。
   - 若多条候选指向同一优惠，优先保留 `source_tier` 更高、信息最完整的那一条。
"""


def _chunks(items: Sequence[RawSignal], size: int) -> Iterable[Sequence[RawSignal]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _extract_explicit_deadline(deadline_str: str) -> Optional[date]:
    """Parse an explicit YYYY-MM-DD / YYYY/MM/DD date if present in deadline text."""
    if not deadline_str:
        return None
    matches = ISO_DATE_RE.findall(deadline_str)
    parsed_dates: List[date] = []
    for y_s, m_s, d_s in matches:
        try:
            parsed_dates.append(date(int(y_s), int(m_s), int(d_s)))
        except ValueError:
            continue
    return max(parsed_dates) if parsed_dates else None


def is_deal_expired(deadline_str: str, today: Optional[date] = None) -> bool:
    """Return True if deadline_str explicitly specifies a date earlier than today."""
    ref_day = today or datetime.now(timezone(timedelta(hours=8))).date()
    parsed = _extract_explicit_deadline(deadline_str)
    if parsed is None:
        return False
    return parsed < ref_day


def is_suspicious_shortlink_deal(deal: VerifiedDeal, raw_signal: Optional[RawSignal] = None) -> Tuple[bool, str]:
    """Check whether the deal URL or external domains contain suspicious shortlinks from non-official sources."""
    if is_shortlink_url(deal.url) and deal.source_tier not in {"official", "press_release"}:
        return True, f"拦截可疑短链直达地址 ({deal.url})"

    if raw_signal and raw_signal.platform == "tiktok":
        short_domains = [d for d in raw_signal.external_domains if is_shortlink_domain(d)]
        if short_domains and deal.source_tier in {"community_ugc", "unverified"}:
            return True, f"拦截 TikTok 可疑短链外链 ({', '.join(short_domains)})"

    return False, ""


def _build_user_prompt(batch: Sequence[RawSignal], now_utc: datetime) -> str:
    beijing = now_utc.astimezone(timezone(timedelta(hours=8)))
    payload = [
        {
            "id": idx + 1,
            "platform": item.platform,
            "source_name": item.source_name,
            "author": item.author,
            "created_at": item.created_at or "unknown",
            "title": item.title,
            "text": item.text[:900],
            "url": item.url,
            "pinned_comment_hint": item.pinned_comment_hint[:300] if item.pinned_comment_hint else "",
            "external_domains": item.external_domains,
            "verification_status": item.verification_status,
            "risk_flags": item.risk_flags,
        }
        for idx, item in enumerate(batch)
    ]
    return (
        f"当前时间（UTC）：{now_utc.strftime('%Y-%m-%d %H:%M UTC')}\n"
        f"当前时间（北京时间）：{beijing.strftime('%Y-%m-%d %H:%M UTC+8')}\n\n"
        "请逐条审核以下候选情报，输出结构化 JSON（包含 is_active_deal, discount_or_credit, deadline, source_tier, risk_note 等字段）。\n"
        "注意：严格拦截已过期活动与无官方背书的可疑短链！\n\n"
        f"候选列表 JSON：\n{json.dumps(payload, ensure_ascii=False, indent=2)}"
    )


class DealVerifier:
    """Gemini-backed structured verifier with deterministic post-filters for expired/shortlink safety."""

    def __init__(self, api_key: str, model: str = "gemini-3.5-flash-lite", batch_size: int = 20) -> None:
        if not api_key:
            raise ValueError("GEMINI_API_KEY is required to run DealVerifier.")
        self.client = genai.Client(api_key=api_key)
        self.model = model
        self.batch_size = max(1, batch_size)

    def verify(self, signals: Sequence[RawSignal]) -> List[VerifiedDeal]:
        """Verify raw signals in batches, returning only active, safe, deduplicated deals."""
        if not signals:
            return []

        now_utc = datetime.now(timezone.utc)
        today_bj = now_utc.astimezone(timezone(timedelta(hours=8))).date()

        signal_by_url = {canonicalize_url(sig.url): sig for sig in signals if sig.url}
        approved: List[VerifiedDeal] = []

        batches = list(_chunks(signals, self.batch_size))
        for idx, batch in enumerate(batches, start=1):
            logger.info("[Verifier] Calling Gemini (%s) batch %d/%d (%d items)...", self.model, idx, len(batches), len(batch))
            prompt = _build_user_prompt(batch, now_utc)
            try:
                response = self.client.models.generate_content(
                    model=self.model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_INSTRUCTION,
                        temperature=0.1,
                        response_mime_type="application/json",
                        response_schema=VerificationBatchResponse,
                    ),
                )
                parsed = self._parse_response(response)
            except Exception as exc:
                logger.error("[Verifier] Batch %d failed: %s", idx, exc)
                continue

            for deal in parsed.items:
                if not deal.is_active_deal:
                    logger.info("[Verifier] Rejected by LLM: %s | reason=%s", deal.title, deal.risk_note)
                    continue

                c_url = canonicalize_url(deal.url)
                raw_sig = signal_by_url.get(c_url)
                if not c_url or raw_sig is None:
                    logger.warning("[Verifier] Dropped deal with unverified/hallucinated URL: %s (%s)", deal.title, deal.url)
                    continue

                if not deal.platform:
                    deal.platform = raw_sig.platform
                if not deal.source_title:
                    deal.source_title = raw_sig.title

                # 确定性风控规则 1：明确拦截已过期活动
                if is_deal_expired(deal.deadline, today=today_bj):
                    logger.info("[Verifier] Blocked expired deal: %s (deadline=%s)", deal.title, deal.deadline)
                    continue

                # 确定性风控规则 2：明确拦截可疑短链
                blocked_short, short_reason = is_suspicious_shortlink_deal(deal, raw_sig)
                if blocked_short:
                    logger.warning("[Verifier] Blocked suspicious shortlink deal: %s | %s", deal.title, short_reason)
                    continue

                # 若原始信号带有待核验/风险标记，补充到 risk_note
                if raw_sig.verification_status in {"pending_verification", "high_risk"} and not deal.risk_note:
                    deal.risk_note = "来源为社区/短视频待核验内容，请以官方活动页为准"

                approved.append(deal)

        return self._deduplicate_verified(approved)

    @staticmethod
    def _parse_response(response: object) -> VerificationBatchResponse:
        parsed = getattr(response, "parsed", None)
        if isinstance(parsed, VerificationBatchResponse):
            return parsed
        text = getattr(response, "text", None) or "{}"
        return VerificationBatchResponse.model_validate_json(text)

    @staticmethod
    def _deduplicate_verified(deals: Sequence[VerifiedDeal]) -> List[VerifiedDeal]:
        tier_rank = {
            "official": 5,
            "press_release": 4,
            "verified_partner": 3,
            "community_ugc": 2,
            "unverified": 1,
        }
        ordered = sorted(deals, key=lambda d: tier_rank.get(d.source_tier, 0), reverse=True)
        seen_urls = set()
        seen_fps = set()
        seen_titles = set()
        unique: List[VerifiedDeal] = []

        for deal in ordered:
            c_url = canonicalize_url(deal.url)
            fp = build_offer_fingerprint(deal.platform, deal.offer_core or deal.title, deal.expire_hint)
            nt = normalize_text_key(deal.title)
            if (c_url and c_url in seen_urls) or (fp and fp in seen_fps) or (nt and nt in seen_titles):
                continue
            if c_url:
                seen_urls.add(c_url)
            if fp:
                seen_fps.add(fp)
            if nt:
                seen_titles.add(nt)
            unique.append(deal)

        return unique
