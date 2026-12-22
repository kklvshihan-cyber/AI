"""Notification formatters and senders for Telegram Bot and IM/generic Webhooks."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Sequence
from urllib.parse import quote_plus

import requests

from pipeline.schema import VerifiedDeal

logger = logging.getLogger(__name__)

TELEGRAM_MAX_CHARS = 4000
DISCORD_MAX_CHARS = 1900

TIER_LABELS = {
    "official": "官方直出",
    "press_release": "正规通稿",
    "verified_partner": "认证合作",
    "community_ugc": "社区情报",
    "unverified": "待核验",
}


def _today_beijing_str() -> str:
    beijing = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=8)))
    return beijing.strftime("%Y-%m-%d")


def format_deals_markdown(deals: Sequence[VerifiedDeal], date_str: str | None = None, tag: str = "") -> str:
    """Format verified deals into clean Markdown for console logs and Webhooks."""
    day = date_str or _today_beijing_str()
    suffix = f" · {tag}" if tag else ""
    if not deals:
        return f"📭 **AI & SaaS 每日优惠日报 ({day}{suffix})**\n\n最近周期内暂未发现新的高价值优惠、联名套餐或免费抵用金活动。"

    lines = [f"🔥 **AI & SaaS 每日优惠日报 ({day}{suffix})** · 共筛选出 **{len(deals)}** 条有效活动\n"]
    for idx, deal in enumerate(deals, start=1):
        tier_cn = TIER_LABELS.get(deal.source_tier, deal.source_tier)
        risk_line = f"- **风险/核验提示**：⚠️ {deal.risk_note}\n" if deal.risk_note else ""
        lines.append(
            f"### {idx}. [{deal.vendor}] {deal.title}（{tier_cn}）\n"
            f"- **活动标题**：{deal.title}\n"
            f"- **优惠详情**：{deal.discount_or_credit}\n"
            f"- **截止日期**：{deal.deadline}\n"
            f"- **申请条件**：{deal.eligibility}\n"
            f"{risk_line}"
            f"- **直达链接**：{deal.url}\n"
        )
    return "\n".join(lines).strip()


def format_deals_telegram_chunks(deals: Sequence[VerifiedDeal], date_str: str | None = None, tag: str = "") -> List[str]:
    """Format verified deals into Telegram HTML messages safely split under 4096 chars."""
    day = date_str or _today_beijing_str()
    suffix = f" · {html.escape(tag)}" if tag else ""
    if not deals:
        return [
            f"📭 <b>AI &amp; SaaS 每日优惠日报 ({html.escape(day)}{suffix})</b>\n\n"
            "最近周期内暂未发现新的真实优惠、联名套餐或免费抵用金活动。"
        ]

    header = (
        f"🔥 <b>AI &amp; SaaS 每日优惠日报 ({html.escape(day)}{suffix})</b>\n"
        f"共筛选出 <b>{len(deals)}</b> 条有效活动：\n"
    )
    chunks: List[str] = []
    current = header

    for idx, deal in enumerate(deals, start=1):
        vendor = html.escape(deal.vendor)
        title = html.escape(deal.title)
        details = html.escape(deal.discount_or_credit)
        deadline = html.escape(deal.deadline)
        eligibility = html.escape(deal.eligibility)
        tier_cn = html.escape(TIER_LABELS.get(deal.source_tier, deal.source_tier))
        url = html.escape(deal.url, quote=True)
        risk_html = (
            f"• <b>风险提示</b>：⚠️ {html.escape(deal.risk_note)}\n"
            if deal.risk_note
            else ""
        )

        block = (
            f"\n<b>{idx}. [{vendor}] {title}</b> <code>[{tier_cn}]</code>\n"
            f"• <b>活动标题</b>：{title}\n"
            f"• <b>优惠详情</b>：{details}\n"
            f"• <b>截止日期</b>：{deadline}\n"
            f"• <b>申请条件</b>：{eligibility}\n"
            f"{risk_html}"
            f'• <b>直达链接</b>：<a href="{url}">点击直达</a>\n'
        )
        if len(current) + len(block) > TELEGRAM_MAX_CHARS:
            chunks.append(current.strip())
            current = block.lstrip()
        else:
            current += block

    if current.strip():
        chunks.append(current.strip())

    return chunks


def send_telegram(
    bot_token: str,
    chat_id: str,
    deals: Sequence[VerifiedDeal],
    tag: str = "",
    timeout: int = 15,
) -> bool:
    """Send formatted deals to Telegram via Bot API."""
    if not bot_token or not chat_id:
        return False

    endpoint = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    chunks = format_deals_telegram_chunks(deals, tag=tag)

    for i, chunk in enumerate(chunks, start=1):
        payload = {
            "chat_id": chat_id,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            resp = requests.post(endpoint, json=payload, timeout=timeout)
            if resp.status_code != 200:
                logger.error("[Telegram] Failed chunk %d/%d: HTTP %s %s", i, len(chunks), resp.status_code, resp.text)
                return False
        except Exception as exc:
            logger.error("[Telegram] Request error on chunk %d/%d: %s", i, len(chunks), exc)
            return False

    logger.info("[Telegram] Sent %d message chunk(s) successfully.", len(chunks))
    return True


def _detect_webhook_type(webhook_url: str, configured_type: str) -> str:
    if configured_type and configured_type != "auto":
        return configured_type
    lower = webhook_url.lower()
    if "open.feishu.cn" in lower or "open.larksuite.com" in lower:
        return "feishu"
    if "oapi.dingtalk.com" in lower:
        return "dingtalk"
    if "qyapi.weixin.qq.com" in lower:
        return "wecom"
    if "hooks.slack.com" in lower:
        return "slack"
    if "discord.com/api/webhooks" in lower or "discordapp.com/api/webhooks" in lower:
        return "discord"
    return "generic"


def _build_webhook_payload(
    webhook_type: str,
    markdown_text: str,
    deals: Sequence[VerifiedDeal],
    date_str: str,
) -> Dict[str, Any]:
    if webhook_type == "feishu":
        return {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": f"AI & SaaS 每日优惠日报 ({date_str})"},
                    "template": "blue",
                },
                "elements": [{"tag": "markdown", "content": markdown_text}],
            },
        }
    if webhook_type == "dingtalk":
        return {
            "msgtype": "markdown",
            "markdown": {
                "title": f"AI & SaaS 每日优惠日报 ({date_str})",
                "text": markdown_text,
            },
        }
    if webhook_type == "wecom":
        return {
            "msgtype": "markdown",
            "markdown": {"content": markdown_text[:4096]},
        }
    if webhook_type == "slack":
        return {"text": markdown_text}
    if webhook_type == "discord":
        return {"content": markdown_text[:DISCORD_MAX_CHARS]}

    return {
        "title": f"AI & SaaS 每日优惠日报 ({date_str})",
        "date": date_str,
        "count": len(deals),
        "markdown": markdown_text,
        "deals": [deal.model_dump() for deal in deals],
    }


def _sign_dingtalk_url(webhook_url: str, secret: str, timestamp_ms: int | None = None) -> str:
    """Append DingTalk HMAC-SHA256 timestamp & sign query params when DINGTALK_SECRET is set."""
    if not secret:
        return webhook_url
    ts = str(timestamp_ms if timestamp_ms is not None else int(time.time() * 1000))
    string_to_sign = f"{ts}\n{secret}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), string_to_sign, digestmod=hashlib.sha256).digest()
    sign = quote_plus(base64.b64encode(digest).decode("utf-8"))
    sep = "&" if "?" in webhook_url else "?"
    return f"{webhook_url}{sep}timestamp={ts}&sign={sign}"


def send_webhook(
    webhook_url: str,
    deals: Sequence[VerifiedDeal],
    webhook_type: str = "auto",
    tag: str = "",
    dingtalk_secret: str = "",
    timeout: int = 15,
) -> bool:
    """Send formatted deals to Feishu/DingTalk/WeCom/Slack/Discord or a generic JSON Webhook."""
    if not webhook_url:
        return False

    date_str = _today_beijing_str()
    resolved_type = _detect_webhook_type(webhook_url, webhook_type)
    markdown_text = format_deals_markdown(deals, date_str=date_str, tag=tag)
    payload = _build_webhook_payload(resolved_type, markdown_text, deals, date_str)
    target_url = _sign_dingtalk_url(webhook_url, dingtalk_secret) if resolved_type == "dingtalk" else webhook_url

    try:
        resp = requests.post(target_url, json=payload, timeout=timeout)
        if not (200 <= resp.status_code < 300):
            logger.error("[Webhook:%s] Failed: HTTP %s %s", resolved_type, resp.status_code, resp.text)
            return False
        if resolved_type == "dingtalk":
            try:
                body = resp.json()
                if isinstance(body, dict) and body.get("errcode", 0) != 0:
                    logger.error("[Webhook:dingtalk] API error: %s", body)
                    return False
            except ValueError:
                pass
    except Exception as exc:
        logger.error("[Webhook:%s] Request error: %s", resolved_type, exc)
        return False

    logger.info("[Webhook:%s] Sent notification successfully.", resolved_type)
    return True
