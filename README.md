# AutoBoss

**本地优先（Local-First）的 AI 自动抓取与筛选候选人简历工作流**（Python 3.11+ + 原生 CDP 被动抓包 + 三级 AI 筛选漏斗 + SQLite 去重库 + FastMCP 协同）。

融合了 [Snseam/boss-zhipin-mcp](https://github.com/Snseam/boss-zhipin-mcp)（招聘端业务闭环与 Canvas 截图兜底）与 [eatmoreduck/boss-zhipin-scraper](https://github.com/eatmoreduck/boss-zhipin-scraper)（无 Playwright 轻量原生 CDP 被动抓包、独立浏览器 Profile 隔离与市场薪资/技能校准）的核心优势。

详细架构设计请参阅 [方案文档](docs/resume-screening-workflow-design.md)。

---

## 核心特性

* **低风控原生 CDP 采集与反封硬防线**：直接连接本机手工登录的独立 Chrome Profile（自动绕过本地代理，并支持按 `cdp.account_id` 为多账号自动隔离独立 `user_data_dir`），严格通过页面真实导航/滚动 + CDP `Network` 被动抓包（**禁止裸调 `fetch('/wapi/...')` 批量扫接口**）。内置账号级（跨岗位累加）**小时/日搜人配额**（默认每小时 ≤ 12 次、每日 ≤ 35 次）、换词 **`25–55s`** 冷却、每 12 次请求强制 **`2–4 分钟`** 拟人休眠、单轮最多 2 城限制，以及 **SQLite 持久化 24h 全局风控冷却锁**（触发 `code=36/37/17/429` 或验证码即跨进程锁死，直至人工解封并通过 `unlock-risk --yes` 显式解锁）。
* **三级 AI 筛选漏斗（省 80%+ 成本）**：
  * **L1 规则硬过滤（0 Token）**：薪资区间、年限、学历、活跃度、已沟通、公司排除等确定性过滤，记录淘汰原因供复盘。
  * **L2 文本 LLM 批量初筛**：支持送审前 PII 脱敏（隐藏姓名/手机号/微信/邮箱/身份证），并发输出 S/A/B/C 分层与 0–100 初分。
  * **L3 Top-N 深度精评**：仅对高潜候选人打开详情页，优先解析详情 JSON，遇到 Canvas 渲染简历自动截图送多模态视觉模型精读，生成 Must-have 逐条核查、风险提示、定制面试追问与破冰话术草稿。
* **多源采集支持**：支持 **BOSS 直聘招聘端（`boss`）**、**本地 PDF/DOCX/TXT/MD 简历目录（`local`）** 与 **零依赖离线演示模式（`demo`）**。
* **市场校准能力**：通过 `market-scan` 统计同城同岗位薪资 P25/P50/P75 与 Top 20 高频技能词，辅助校准 `profile.yaml`。
* **人机协同（Human-in-the-loop）**：输出中文 Markdown 决策看板 + Excel 友好 UTF-8 BOM CSV + 飞书/企微 Webhook 通知；**严格禁止向未人工 `approve` 的候选人打招呼**，`greet` 默认 `dry-run` 预览。
* **CLI + FastMCP 双入口 + Agent Skill**：支持命令行批处理、FastMCP 工具接入 AI 桌面客户端，以及 `SKILL.md` 工作流规范。

---

## 快速开始（Windows PowerShell）

### 1. 安装依赖

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

### 2. 零配置离线演示（推荐第一步体验）

无需登录浏览器、无需配置 API Key，直接跑通全链路（采集 → L1/L2/L3 含 Canvas PNG 视觉夹具 → SQLite 入库 → 生成 Markdown & CSV 报告）：

```powershell
autoboss demo-run
```

### 3. 配置你的招聘岗位与模型

```powershell
Copy-Item .env.example .env
Copy-Item config\profile.example.yaml config\profile.yaml
Copy-Item config\settings.example.yaml config\settings.yaml
```

编辑 `.env`（填入 OpenAI 兼容接口地址与 API Key，支持 OpenAI / DeepSeek / 通义千问 / Gemini OpenAI 兼容端点 / 本地 Ollama）以及 `config/profile.yaml`（岗位 JD、关键词、L1 过滤规则与评分 Rubric）。

### 4. 实战工作流

```powershell
# 1. 启动独立 Chrome Profile（首次手工扫码登录 BOSS 直聘招聘端）
autoboss setup-chrome

# 2. (可选) 统计同城同岗市场薪资带与高频技能词（未启动 Chrome 时可加 --demo 离线体验）
autoboss market-scan --keyword "AI Agent" --city "上海" --profile config\profile.yaml

# 3. 环境与配额预检
autoboss check --profile config\profile.yaml

# 4. 执行抓取与三级 AI 筛选（或 --mode local --local-dir .\resumes 筛本地简历）
autoboss run --profile config\profile.yaml --mode boss

# 5. 查看漏斗状态 & 审阅 data/reports/ 下的 Markdown/CSV 报告
autoboss status --profile config\profile.yaml

# 6. 人工审批通过指定候选人，并先 dry-run 预览打招呼话术
autoboss approve "cand_01" "cand_02" --profile config\profile.yaml
autoboss greet --profile config\profile.yaml

# 7. 确认无误后执行限速打招呼
autoboss greet --profile config\profile.yaml --execute

# 8. 定期清理过期原始抓包与截图（隐私保护）
autoboss purge --older-than 14
```

---

## 接入 MCP 客户端（Antigravity / Claude Desktop / Cursor / Codex）

**推荐用法（MCP-First，在 AI Agent 对话中直接发号施令，无需额外配置外部 LLM API Key）**：

在 MCP 配置文件（例如 Antigravity 的 `~/.gemini/config/mcp_config.json`）中注册 `autoboss`：

```json
{
  "mcpServers": {
    "autoboss": {
      "command": "/path/to/AutoBoss/.venv/Scripts/autoboss-mcp.exe",
      "env": {
        "AUTOBOSS_WORKDIR": "/path/to/AutoBoss"
      }
    }
  }
}
```

### 17 个内置 MCP 工具
* **浏览器、环境与风控锁**：`autoboss_launch_browser`（按 `account_id` 启动隔离 Chrome Profile）、`autoboss_check_environment`（核验登录态、风险冷却锁与小时/日配额）、`autoboss_clear_risk_lock`（查看或人工恢复后显式解除持久化风控冷却锁）
* **沟通收件箱（主动发消息/新招呼）**：`autoboss_list_inbound_candidates`（列出新招呼/未读主动消息并支持按职位过滤与入库）、`autoboss_inspect_inbound_candidate`（只读点开会话提取在线简历、聊天记录与 Canvas 截图）
* **岗位配置与市场校准**：`autoboss_configure_job`（自然语言生成 `profile.yaml`）、`autoboss_market_calibration`（薪资带与高频词分析）
* **Agent 原生筛选闭环（零外部 API Key）**：`autoboss_collect_candidates`（采集 + L1 过滤返回候选人给 Agent 审阅）、`autoboss_fetch_candidate_detail`（抓取详情/Canvas 截图）、`autoboss_save_evaluation`（写入 Agent 评分与话术）
* **批量无人值守流水线**：`autoboss_run_screening`（调用外部/本地 LLM 全自动跑完 L1→L2→L3）
* **查询、审批与触达**：`autoboss_pipeline_status`、`autoboss_list_candidates`、`autoboss_get_candidate_detail`、`autoboss_review_decision`、`autoboss_export_report`、`autoboss_greet_approved`（默认 `dry_run=True` 预览）

---

## 测试与代码检查

```powershell
pytest -v
ruff check src tests
```

---

## 合规与安全提示

* 本项目仅限本地自用与合法招聘辅助，使用前请遵守目标平台服务条款及个人信息保护相关法规。
* `data/`、`.env`、`config/profile.yaml`、`config/settings.yaml` 默认均已加入 `.gitignore`，切勿将候选人简历、截图或登录 Profile 提交至代码仓库。
