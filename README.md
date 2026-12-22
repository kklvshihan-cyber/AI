# AI & SaaS 每日优惠自动化监控（AI/SaaS Deals Monitor）

自动化抓取 **OpenAI、Google Gemini、Anthropic、HubSpot、Notion、Cloudflare、AWS** 等 AI/SaaS 厂商的最新**价格优惠、联名套餐（Bundle）、抵用金（Credits）、买一送一（BOGO）与限时免费活动**。

支持 **5 大情报源**（RSS、搜索 API、X/Twitter、TikTok、Playwright 官方定价/活动页快照 Diff），经过**统一 Schema 清洗与指纹去重**、**Gemini 结构化审查（拦截过期活动与可疑短链）**后，通过 **Telegram Bot** 或 **Webhook**（飞书 / 钉钉 / 企业微信 / Slack / Discord / 自定义 JSON）每日自动推送，并原生适配 **GitHub Actions 快速源/重型源分治调度**。

---

## 核心特性与架构

```text
┌─────────────────── 快速源 (GitHub Actions Job 1) ───────────────────┐
│  • RSS (Business Wire / PR Newswire / Reddit / Google News 24h)     │
│  • 搜索 API (Tavily / DuckDuckGo 24h)                               │
│  • X / Twitter (sources/x_monitor.py: 账号列表 + 关键词 24h)        │
│  • TikTok (sources/tiktok_monitor.py: 兑换码/置顶评论/外链风险标注)  │
└───────────────────────────────┬─────────────────────────────────────┘
                                │  各自 try/except 隔离，单源失败不阻断
┌─────────────────── 重型源 (GitHub Actions Job 2) ───────────────────┐
│  • 官方页快照 (sources/official_pages.py + config/official_pages.yaml)│
│    Playwright 渲染 -> 剥离导航/页脚 -> snapshots/ Diff              │
│    仅在「价格 / 抵用金 / 促销横幅 / 截止时间」变更时触发              │
└───────────────────────────────┬─────────────────────────────────────┘
                                ▼
             统一 Schema & 去重 (pipeline/dedup.py)
     canonical_url (去 UTM) + (platform, offer_core, expire_hint) 指纹
                  支持 JSON 或 SQLite 状态库持久化
                                ▼
             Gemini 结构化审查 (pipeline/verifier.py)
   输出 is_active_deal / discount_or_credit / deadline / source_tier / risk_note
                 明确拦截已过期活动与可疑短链
                                ▼
               通知推送 (pipeline/notifier.py)
       Telegram Bot (HTML 分段) / 飞书 / 钉钉 / 企微 / Slack / Discord
```

---

## 目录结构

```text
ai-saas-deals-monitor/
├── .github/workflows/
│   └── daily_deals.yml          # GitHub Actions 定时部署（拆分 fast-sources 与 heavy-official-pages）
├── config/
│   └── official_pages.yaml      # 官方定价页、活动落地页、创业抵用金页清单
├── data/
│   └── seen_deals.json          # JSON 去重状态库（也支持切换为 SQLite: data/deals_state.db）
├── snapshots/
│   └── .gitkeep                 # 官方页面正文历史快照目录（自动保存与 Diff）
├── sources/
│   ├── __init__.py
│   ├── rss_monitor.py           # Business Wire / PR Newswire / Reddit / Google News RSS
│   ├── search_monitor.py        # Tavily & DuckDuckGo Search 24h 检索
│   ├── x_monitor.py             # X/Twitter 目标账号 + 关键词 24h 监控 (author/text/url/created_at)
│   ├── tiktok_monitor.py        # TikTok 优惠/兑换码、置顶评论线索、外链域名提取与风险标记
│   └── official_pages.py        # Playwright 渲染、去噪与关键字段 Diff 触发器
├── pipeline/
│   ├── __init__.py
│   ├── config.py                # 环境变量、默认厂商/账号/关键词配置
│   ├── schema.py                # 统一 RawSignal & VerifiedDeal Schema
│   ├── dedup.py                 # canonical_url 清洗 + 指纹去重 + JSON/SQLite 存储
│   ├── verifier.py              # Gemini 结构化审查（拦截过期活动与可疑短链）
│   └── notifier.py              # Telegram Bot & 通用/IM Webhook 推送
├── tests/
│   └── test_pipeline.py         # 单元测试
├── main.py                      # 主入口（支持 --mode fast|heavy|all, --dry-run, --hours）
├── requirements.txt             # 快速源轻量依赖
├── requirements-playwright.txt  # 重型源依赖（含 Playwright）
├── .env.example
└── README.md
```

---

## 各数据源接入与风控说明

### 1. X / Twitter 监控（`sources/x_monitor.py`）
支持按目标账号列表（默认含 `OpenAI`, `GoogleDeepMind`, `GoogleAI`, `AnthropicAI`, `NotionHQ`, `HubSpot`, `Cloudflare`, `awscloud` 等）与优惠关键词拉取近 24 小时内容，输出 `author`、`text`、`url`、`created_at`，按优先级自动选择合规通道：
1. **官方 X API v2**（配置 `X_BEARER_TOKEN`）
2. **自建 RSSHub / Nitter RSS**（配置 `X_RSSHUB_BASE_URL`）
3. **搜索引擎降级**（留空以上两项时，自动通过 Tavily / DuckDuckGo `site:x.com` 检索近 24 小时帖子）

### 2. TikTok 监控（`sources/tiktok_monitor.py`）
按关键词检索优惠/兑换码相关视频，自动提取**标题、描述、置顶评论/兑换码线索与外链域名**，按优先级支持：
1. **自定义/官方 TikTok API 端点**（配置 `TIKTOK_API_ENDPOINT`）
2. **Apify TikTok Scraper REST API**（配置 `APIFY_API_TOKEN`）
3. **搜索引擎降级**（通过 Tavily / DuckDuckGo `site:tiktok.com` 检索）
- **风控标注**：所有 TikTok UGC 内容自动标记 `pending_verification`；一旦检测到可疑短链域名（`bit.ly`、`tinyurl.com`、`linktr.ee`、`t.me` 等）或引导私信/加群特征，自动升级为 `high_risk`，交由下游 `pipeline/verifier.py` 严格拦截。

### 3. 官方网址快照监控（`sources/official_pages.py`）
- 在 `config/official_pages.yaml` 中维护官方定价页、活动落地页与创业抵用金页列表。
- 使用 **Playwright**（Chromium Headless，自动屏蔽图片/字体提速，带单页超时保护；无 Playwright 或单页超时时可按配置降级至 HTTP 抓取）渲染正文。
- 剥离 `<nav>`、`<footer>`、`<aside>`、Cookie 弹窗等噪音，但**保留顶部促销横幅**。
- 与 `snapshots/<id>.txt` 历史快照做 Diff，**仅当变更行命中「价格、抵用金、促销横幅或截止时间」四类关键词/正则时才触发告警**，过滤普通文案微调。
- 默认 `OFFICIAL_PAGES_SKIP_INITIAL_BASELINE=true`：首次运行仅建立基线快照，不刷屏推送。

### 4. 统一去重与状态库（`pipeline/dedup.py`）
- 自动清洗 `utm_*`、`fbclid`、`gclid`、`ref`、`si`、`s`、`t` 等追踪参数并统一 `twitter.com` → `x.com` 生成 `canonical_url`。
- 结合 `(platform, offer_core, expire_hint)` 生成 SHA-256 指纹去重（官方定价页因 URL 固定，支持按新活动指纹反复触发而不漏报）。
- 支持 **JSON（`STATE_BACKEND=json`，默认，便于 Git 审计）** 与 **SQLite（`STATE_BACKEND=sqlite`，适合高频大规模数据）** 两种状态库一键切换。

### 5. Gemini 结构化审查（`pipeline/verifier.py`）
- 调用 `google-genai` 输出严格 JSON Schema：
  - `is_active_deal`（是否有效优惠）
  - `discount_or_credit`（优惠详情）
  - `deadline`（截止日期）
  - `source_tier`（`official` / `press_release` / `verified_partner` / `community_ugc` / `unverified`）
  - `risk_note`（风险与核验提示）
- **双层拦截**：除 LLM 审核外，代码层对**显式过期日期**与**非官方可疑短链**做确定性二次硬拦截，并校验返回链接确实来自抓取原文（防止幻觉链接）。

---

## 本地运行与调试

需要 **Python 3.10+**（推荐 3.11）。

```bash
# 1. 创建并激活虚拟环境
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

# 2. 安装依赖
# 仅跑快速源（RSS / Search / X / TikTok）：
pip install -r requirements.txt
# 如需同时运行 Playwright 官方页快照：
pip install -r requirements-playwright.txt
python -m playwright install chromium

# 3. 配置环境变量
cp .env.example .env
# 编辑 .env，填入 GEMINI_API_KEY 及 Telegram / Webhook 配置

# 4. 调试预览（--dry-run 不推送、不写入状态库、不覆盖 snapshots/）
python main.py --mode fast --dry-run --hours 48
python main.py --mode heavy --dry-run
python main.py --mode all --dry-run

# 5. 正式运行
python main.py --mode all

# 6. 运行单元测试
python -m unittest discover -s tests -v
```

---

## GitHub Actions 定时部署

内置 `.github/workflows/daily_deals.yml` 已拆分为两个隔离 Job：
1. **`fast-sources`**（`timeout-minutes: 10`）：只安装 `requirements.txt`，运行 RSS / Search / X / TikTok，更新 `data/`。
2. **`heavy-official-pages`**（`timeout-minutes: 18`，`if: always()`）：安装 Playwright + Chromium，运行官方页快照 Diff，更新 `snapshots/` 与 `data/`。即使 `fast-sources` 异常也不会阻断官方页监控。

### Secrets 配置清单

打开 GitHub 仓库 → **Settings** → **Secrets and variables** → **Actions** → **Secrets**：

| Secret 名称 | 是否必填 | 说明 |
| :--- | :---: | :--- |
| `GEMINI_API_KEY` | **必填** | [Google AI Studio](https://aistudio.google.com/apikey) 获取的 Gemini API Key |
| `TELEGRAM_BOT_TOKEN` | 推送必填* | Telegram `@BotFather` 创建机器人获取的 Token |
| `TELEGRAM_CHAT_ID` | 推送必填* | 接收消息的 Chat ID（个人/群组/频道） |
| `WEBHOOK_URL` | 可选* | 飞书 / 钉钉 / 企业微信 / Slack / Discord / 自定义 Webhook 地址 |
| `DINGTALK_SECRET` | 可选 | 若钉钉机器人启用了「加签」安全设置，填入 `SEC` 开头密钥；使用「自定义关键词（如 `优惠`）」时留空 |
| `TAVILY_API_KEY` | 可选 | [Tavily](https://app.tavily.com/) 搜索 Key（留空自动回退 DuckDuckGo） |
| `X_BEARER_TOKEN` | 可选 | X API v2 Bearer Token（留空自动回退搜索或 RSSHub） |
| `X_RSSHUB_BASE_URL` | 可选 | 自建 RSSHub 实例地址（如 `https://your-rsshub.example.com`） |
| `APIFY_API_TOKEN` | 可选 | Apify Token（用于调用 TikTok Scraper Actor，留空回退搜索） |
| `TIKTOK_API_ENDPOINT` | 可选 | 自定义合规 TikTok 搜索接口地址 |
| `TIKTOK_API_KEY` | 可选 | 自定义 TikTok 接口鉴权 Key |

> *注：`TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID` 与 `WEBHOOK_URL` 至少配置一种即可收到推送，也可同时配置。

### 仓库权限与首次验证
1. 进入 **Settings** → **Actions** → **General** → **Workflow permissions**，确认启用 **Read and write permissions**（用于自动提交 `data/` 与 `snapshots/`）。
2. 进入 **Actions** → **Daily AI & SaaS Deals Monitor** → 点击 **Run workflow**：
   - 建议先选 `mode: heavy` 且 `dry_run: false` 跑一次，自动初始化 `snapshots/` 基线文件并提交回仓库。
   - 再选 `mode: fast` + `dry_run: true` 预览快速源筛选效果，确认无误后日常就会在每天北京时间 **21:00**（UTC `13:00`）自动运行。

### 钉钉机器人快速配置说明
- **自定义关键词模式（推荐）**：在钉钉群机器人安全设置中添加关键词 `优惠`，仅需填写 `WEBHOOK_URL`（GitHub Secrets 或本地 `.env`）。
- **加签模式**：同时填写 `WEBHOOK_URL` 和 `DINGTALK_SECRET`（`SEC` 开头密钥），程序与本地脚本 `scripts/push_dingtalk.ps1` 均会自动计算 HMAC-SHA256 签名。
- **本地单独测试钉钉推送（免 Python 依赖）**：
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts/push_dingtalk.ps1 -ReportPath reports/2026-12-22.md
  ```
