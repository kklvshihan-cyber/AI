"""Unified data schemas shared across all collectors and pipeline stages."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

SourceTier = Literal[
    "official",
    "press_release",
    "verified_partner",
    "community_ugc",
    "unverified",
]


@dataclass
class RawSignal:
    """Unified raw signal emitted by RSS, Search, X, TikTok, or Official Page Diff collectors."""

    platform: str  # e.g. "rss", "search", "x", "tiktok", "official_page"
    source_name: str  # e.g. "RSS:BusinessWire-Tech", "X:@OpenAI", "TikTok", "Official:openai-pricing"
    title: str
    text: str
    url: str
    canonical_url: str = ""
    author: str = ""
    created_at: Optional[str] = None
    matched_vendors: List[str] = field(default_factory=list)
    pinned_comment_hint: str = ""
    external_domains: List[str] = field(default_factory=list)
    verification_status: str = "normal"  # "normal" | "pending_verification" | "high_risk"
    risk_flags: List[str] = field(default_factory=list)
    extra: Dict[str, Any] = field(default_factory=dict)


class VerifiedDeal(BaseModel):
    """Structured deal decision returned by Gemini verifier."""

    # 核心审查字段（严格按要求输出）
    is_active_deal: bool = Field(
        description="是否为当前真实有效且未过期的价格优惠、联名套餐、抵用金、买一送一或限时免费活动"
    )
    discount_or_credit: str = Field(
        description="优惠详情：具体折扣力度、抵用金金额、联名套餐内容、买一送一或限时免费规则"
    )
    deadline: str = Field(
        description="截止日期（优先 YYYY-MM-DD 格式；若原文未明确写明，填“未明确（建议尽快查看）”"
    )
    source_tier: SourceTier = Field(
        description="信息源可信度分级：official / press_release / verified_partner / community_ugc / unverified"
    )
    risk_note: str = Field(
        default="",
        description="风险或核验提示（如短链风险、UGC 需人工核验、地区/新客/绑卡限制、已过期原因等；无明显风险可填空字符串）",
    )

    # 中文展示与指纹去重字段
    title: str = Field(description="简洁清晰的中文活动标题")
    vendor: str = Field(description="涉及厂商名称，如 OpenAI、Google Gemini、AWS、Notion、HubSpot、Cloudflare 等")
    eligibility: str = Field(description="申请条件与限制（如新用户、初创公司、学生、需绑卡等）")
    url: str = Field(description="活动直达链接（必须严格原样取自输入候选条目的 url，严禁编造或修改）")
    platform: str = Field(default="", description="对应输入条目的 platform 标识")
    offer_core: str = Field(
        default="",
        description="用于指纹去重的核心优惠归一化短语（英文小写，如 'aws activate 1000 credits' 或 'notion plus 6 months free'）",
    )
    expire_hint: str = Field(
        default="unknown",
        description="用于指纹去重的截止日期提示（YYYY-MM-DD 或 YYYY-MM 或 'unknown'）",
    )
    source_title: str = Field(default="", description="对应的原始标题，便于追踪与去重")


class VerificationBatchResponse(BaseModel):
    """Batch structured JSON response returned by Gemini."""

    items: List[VerifiedDeal] = Field(
        default_factory=list,
        description="逐条审查后的结果列表（仅返回可能是优惠的条目；明显无关新闻可省略，过期/高风险活动须设 is_active_deal=false 并填写 risk_note）",
    )
