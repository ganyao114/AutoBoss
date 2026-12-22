# AutoBoss：AI 自动抓取与筛选候选人简历工作流方案文档

> **版本**：v1.2（已完成 M1–M3 全量实现与双路 QA 安全加固，154 项测试全绿）  
> **技术栈**：Python 3.11+（已在 3.12.3 验证）+ Pydantic v2 + 原生 CDP (`websockets`) + SQLite + Typer/Rich + FastMCP  
> **参考项目**：[Snseam/boss-zhipin-mcp](https://github.com/Snseam/boss-zhipin-mcp)（招聘端 MCP 闭环）、[eatmoreduck/boss-zhipin-scraper](https://github.com/eatmoreduck/boss-zhipin-scraper)（纯 CDP 被动抓包与市场分析）

---

## 1. 背景与目标

### 1.1 核心痛点
在 BOSS 直聘等平台做主动寻才（Sourcing）时，HR 与用人经理通常面临四类效率瓶颈：
1. **搜索重复劳动**：同一岗位需轮询多个技能同义词反复翻页，跨关键词大量重复候选人，人工肉眼去重耗时。
2. **反爬与信息提取难**：列表薪资等字段存在字体混淆，部分完整简历使用 HTML5 Canvas 渲染无法直接复制文本。
3. **纯视觉 AI 成本高、风控重**：若对所有候选人逐一点开详情页并截图喂给多模态大模型，既容易因高频点击详情触发企业号风控，也会造成高昂的视觉 Token 开销。
4. **筛选标准飘移**：JD 描述往往偏理想化，缺乏对当前市场薪资带与高频技能词的客观校准。

### 1.2 项目目标（Goals）
构建一套本地优先（Local-First）的 **AI 自动抓取与筛选候选人简历工作流（AutoBoss）**，实现：
* **低风控采集**：复用本地已登录的独立 Chrome 会话，通过原生 Chrome DevTools Protocol（CDP）被动拦截网络响应，绕开前端字体反爬。
* **高性价比三级漏斗**：规则硬过滤（0 Token）→ 文本模型批量初筛 → 仅对 Top 候选人触发完整简历/Canvas 截图多模态精读。
* **断点续跑与可审计**：使用本地 SQLite 持久化候选人库、每次筛选评分理由与淘汰原因，支持跨关键词去重与中断恢复。
* **人机协同（Human-in-the-loop）**：自动产出结构化决策报告（Markdown / CSV），由人工复核勾选后再按安全速率执行打招呼，杜绝失控群发。

### 1.3 明确非目标（Non-Goals & 红线）
* **不绕过反作弊与验证机制**：不自动破解滑块、验证码或伪造风控指纹；遇到风控提示立即熔断暂停，交由人工处理。
* **不做无人值守全自动群发打招呼**：企业招聘账号封禁成本极高，任何对外触达动作必须经过人工确认并受每日硬配额限制。
* **不将候选人敏感信息上传至非授权公共存储**：默认本地落盘、支持 LLM 送审前脱敏与定期清理机制。

---

## 2. 参考项目能力融合策略

AutoBoss 不做简单拼接，而是取两个开源项目各自最成熟的工程设计进行分层融合：

| 层次 | 吸收自 `boss-zhipin-mcp`（招聘端） | 吸收自 `boss-zhipin-scraper`（求职端） | AutoBoss 融合落地方式 |
| :--- | :--- | :--- | :--- |
| **浏览器与连接层** | `127.0.0.1`/`localhost` 自动 `no_proxy` 代理加固 | `--setup-chrome` 独立 Profile（端口 `9222`）、去 Playwright 化、轻量原生 CDP | 独立 Chrome Profile + 原生 CDP WebSocket 客户端，零重型自动化框架特征 |
| **数据采集层** | 多关键词轮询、Canvas 简历截图 OCR、二维码解析永久分享链接（`zpurl.cn`） | CDP `Network` 域被动监听页面原生 API 响应，直接提取明文 JSON 绕过字体反爬 | **列表与基础详情优先走被动抓包**；仅对 Top 候选人的 Canvas/附件简历启用截图兜底 |
| **配置与校准层** | `search_profile.yaml`（岗位画像、关键词、过滤与打分配置） | 竞品岗位抓取 + `job_summary.py` 市场薪资分布与高频技能词统计 | 可选前置调研脚本抓取同城同岗 JD，自动辅助生成/校准 `profile.yaml` |
| **持久化与风控** | `expectId` 跨会话去重、冷却时间（Cooldown）与每日配额控制 | 自然滚动触发加载、随机停顿延时、`--check` 启动预检 | 升级为 SQLite 事务库 + 状态机 + 异常熔断器（Circuit Breaker） |
| **交互与编排层** | FastMCP Server（`boss_*` 工具集，供 AI 客户端交互调用） | CLI 批处理脚本 + `SKILL.md` 范式，输出结构化 JSON/CSV | **采集/初筛走离线 CLI 批处理**（稳健省上下文），**复核/触达走 MCP 工具** |

---

## 3. 整体系统架构

```mermaid
flowchart TD
    subgraph S0["Stage 0：岗位画像校准（可选）"]
        M1["抓取同城同类在招 JD"] --> M2["统计薪资分布与高频技能词"]
        M2 --> P["生成/更新 profile.yaml"]
    end

    subgraph S1["Stage 1：低风控采集层（原生 CDP）"]
        C0["独立 Chrome Profile<br/>人工扫码登录 127.0.0.1:9222"] --> C1["Preflight 预检<br/>连通性 / 登录态 / 配额"]
        C1 --> C2["多关键词轮询 + 自然滚动"]
        C2 --> C3["CDP Network 被动拦截 JSON<br/>绕过 DOM 字体反爬"]
        C2 -.-> CB["风控熔断器<br/>遇滑块/异常立即暂停通知人工"]
    end

    subgraph S2["Stage 2：清洗与持久化层"]
        C3 --> D1["按 expectId 去重标准化"]
        D1 --> DB[("SQLite 本地库<br/>autoboss.db + raw 快照")]
    end

    subgraph S3["Stage 3：三级 AI 筛选漏斗"]
        DB --> L1["L1 规则引擎硬过滤<br/>0 Token：薪资/学历/年限/状态"]
        L1 -->|淘汰并记因| DB
        L1 -->|通过| L2["L2 文本 LLM 批量初筛<br/>低成本模型：S/A/B/C 分层 + 0-100 初分"]
        L2 -->|Top N 候选人| L3["L3 深度精筛<br/>打开详情：抓完整 JSON / Canvas 截图视觉 OCR"]
        L3 --> L3S["高能力模型深度评估<br/>核对 Must-have / 风险点 / 面试追问 / 破冰话术"]
        L3S --> DB
    end

    subgraph S4["Stage 4：报告输出与人机协同"]
        DB --> R1["导出 Markdown 决策看板 + CSV 表格"]
        R1 --> H["人工复核与勾选（Human-in-the-loop）"]
        H -->|确认名单| MCP["MCP 交互层 / CLI 限速打招呼"]
    end

    P --> C2
    P --> L1
    P --> L2
    P --> L3S
```

---

## 4. 端到端工作流详细设计

### 4.1 Phase 0：环境初始化与启动预检（Preflight）
每次执行工作流前自动执行预检命令（如 `autoboss check`）：
1. **启动独立浏览器**：使用专用 `--user-data-dir` 启动本机 Chrome/Edge（默认开启 `--remote-debugging-port=9222`），与个人日常浏览器完全隔离；并自动在进程内设置 `NO_PROXY=127.0.0.1,localhost`，避免 Clash/系统代理劫持本地 CDP WebSocket。
2. **人工登录确认**：首次启动由人工完成扫码登录与安全校验，登录态持久化在独立 Profile 中，后续免重复扫码。
3. **预检项校验**：
   * CDP 端口 `127.0.0.1:9222` 可达且存在目标标签页；
   * 当前账号处于招聘者端有效登录态（非登录页/验证页）；
   * 当日配额尚未耗尽（查询 SQLite `actions` 表）；
   * `profile.yaml` 校验通过且 LLM API 可连通。

### 4.2 Phase 1：岗位筛选画像（`profile.yaml`）
每个招聘岗位对应一份独立的 YAML 配置文件，统一驱动「搜索关键词、规则过滤、AI 打分、风控配额」四个环节：

```yaml
job:
  id: "senior-ai-agent-eng-2026"
  title: "高级 AI Agent 工程师"
  city: "上海"
  salary_range_k: [25, 45]      # 月薪预算区间（单位：K）
  experience_years: [3, 10]     # 期望工作年限
  education_min: "本科"
  jd_summary: |
    负责企业级 AI Agent 编排框架与工作流引擎研发，有 Python/TypeScript 实战经验，
    熟悉 LLM Function Calling、MCP、RAG 评测与工程化落地。

search:
  keywords:
    - "AI Agent"
    - "LLM 应用开发"
    - "大模型工程"
    - "MCP"
    - "LangGraph"
  max_pages_per_keyword: 4      # 单关键词最多翻页数
  max_new_candidates_per_run: 150

filter_l1:                      # L1 规则硬过滤（0 Token）
  max_expected_salary_k: 50     # 留 10%~15% 议薪缓冲
  min_years: 2
  max_age: 42
  exclude_active_status: ["半年前活跃", "1年前活跃"]
  exclude_already_contacted: true
  exclude_companies_contains: [] # 可选：规避特定竞对/已离职公司
  required_any_keywords: []      # 可选：强命中基础词

scoring_rubric:                 # L2 & L3 AI 评估标准
  must_have:
    - "具备真实生产环境 LLM/Agent 项目落地经验（非纯 Demo/调包）"
    - "扎实的 Python 或 TypeScript 后端工程能力"
  nice_to_have:
    - "熟悉 MCP 协议、Browser Automation 或复杂工作流编排"
    - "有高并发系统架构或开源项目贡献经历"
  red_flags:
    - "近 3 年跳槽超过 3 次且无合理解释"
    - "简历仅有培训班/套壳项目经历"
  l2_pass_threshold: 72         # 进入 L3 精读的初筛分数线
  l3_top_k: 15                  # 单次运行最多精读人数（控制风控与成本）

rate_limit:                     # 安全风控参数
  scroll_delay_sec: [3.0, 7.5]
  keyword_cooldown_sec: [20, 45]
  detail_view_delay_sec: [8.0, 18.0]
  daily_max_detail_views: 40
  daily_max_greetings: 20
```

> **可选前置步骤（市场校准）**：若对某新岗位薪资或搜人关键词拿不准，可先运行 `autoboss market-scan --keyword "AI Agent" --city 上海 --pages 3`，借助求职端岗位列表统计出市场主流薪资分位（P25/P50/P75）与 Top 20 技能高频词，自动给出 `profile.yaml` 的修订建议。

### 4.3 Phase 2：候选人列表采集（纯 CDP 被动拦截）
1. **触发机制**：通过 CDP `Page.navigate` / 真实点击输入关键词切换筛选条件，再以拟人步长滚动列表容器，触发前端原生分页请求。
2. **被动网络监听**：
   * 预先开启 `Network.enable`；
   * 监听 `Network.responseReceived` 事件，匹配 BOSS 招聘端推荐/搜索牛人列表接口 URL 模式；
   * 当对应 `requestId` 触发 `Network.loadingFinished` 后，调用 `Network.getResponseBody` 读取原始 JSON 响应；
   * 解析出候选人唯一键（`expectId` / `encryptGeekId`）、基础履历摘要、明文期望薪资、学历、年龄、活跃度、技能标签等。
3. **增量去重**：以 `expectId` 查重——已存在于 SQLite 中且在设定冷却期（如 30 天）内评估过的候选人直接跳过，不重复消耗 AI 额度。
4. **风控熔断**：持续监控响应状态码、业务错误码及页面 URL/DOM 特征（如跳转安全验证、弹出滑块或频繁提示“操作过快”）。一旦触发，**立即保存断点进度并中止本次采集**，向终端/通知通道发出告警，待人工处理验证后再恢复。

### 4.4 Phase 3：三级 AI 智能筛选漏斗

#### L1：确定性规则硬过滤（0 Token，本地毫秒级）
* 执行 `filter_l1` 配置的薪资上限、工作年限、学历、活跃度、是否已沟通等确定性检查。
* 淘汰候选人标记为 `L1_REJECTED` 并写入具体 `reject_reason`（如 `salary_exceeded: 55K > 50K`），便于事后审计是否因规则过严误杀好人选。

#### L2：文本 LLM 批量初筛（低成本模型，快速收口）
* **输入**：将 L1 通过的候选人按批次（如每批 5~10 人，或单人并发但复用固定 System Prompt + JD 缓存）组装为紧凑 JSON（支持开启 PII 脱敏，隐藏真实姓名/联系方式，仅传 `candidate_id` 与履历信息）。
* **模型选择**：轻量高性价比文本模型（如 Gemini Flash / DeepSeek / Qwen / GPT-4o-mini 等，支持 OpenAI 兼容接口切换）。
* **强制 Structured Output Schema**：
  ```json
  {
    "candidate_id": "exp_983412",
    "prelim_score": 84,
    "tier": "A",
    "match_highlights": [
      "4 年 Python 后端 + 1.5 年生产级 Agent 编排经验",
      "主导过企业知识库与工具调用平台落地"
    ],
    "gaps_or_risks": [
      "未明确提及 MCP 协议经验",
      "最近一段在职 10 个月，需确认离职动机"
    ],
    "need_deep_dive": true,
    "reasoning": "核心工程背景与业务场景高度吻合，值得进入深度简历核查。"
  }
  ```
* **收口策略**：仅保留 `prelim_score >= l2_pass_threshold` 且排名前 `l3_top_k` 的候选人进入 L3。

#### L3：Top-N 深度精筛（接口 JSON 优先 + Canvas 视觉兜底）
仅针对少量高潜候选人（通常每次 10~20 人）低频点开简历详情页（每次间隔 8~18 秒）：
1. **双路提取**：
   * **主通道**：通过 CDP `Network` 拦截详情页接口返回的结构化项目经历与教育背景。
   * **兜底通道**：若详情内容以 HTML5 `<canvas>` 绘制、接口字段被加密或存在图片附件简历，自动滚动并截取简历容器截图（参考 `boss-zhipin-mcp` 的 Canvas 截图方案），送入多模态视觉模型提取完整项目细节。
2. **深度评估输出**：
   * 逐条对照 `must_have` / `nice_to_have` / `red_flags` 给出最终评分（0~100）与 `S/A/B/C` 最终评级；
   * 生成 **2~3 个针对该候选人履历的定制面试追问点**；
   * 生成 **1 段个性化破冰打招呼草稿**（避免千篇一律的模板消息）；
   * 可选：解析分享二维码保存永久分享链接（`zpurl.cn`），便于直接转发给用人经理。

### 4.5 Phase 4：报告输出与人工复核触达
1. **自动产出两份文件**：
   * `reports/<job_id>_<YYYYMMDD_HHMM>.md`：面向阅读的决策看板，包含：
     * 本次运行漏斗统计（扫描总数 → 新增去重 → L1 通过 → L2 推荐 → L3 精评 → 耗时与 Token 成本）；
     * Top 候选人横向对比总表；
     * 每位 S/A 级候选人的详情卡片（评分、亮点、风险、面试建议问题、打招呼草稿、分享链接）。
   * `reports/<job_id>_<YYYYMMDD_HHMM>.csv`：标准化宽表，方便直接导入飞书多维表格、Notion 或公司 ATS。
2. **人工复核与 MCP 触达**：
   * 你可以在审阅报告后，通过 CLI（`autoboss approve <ids>`）或在 AI 客户端调用 MCP 工具（如 `autoboss_review_top`、`autoboss_approve`、`autoboss_greet_approved`）对勾选的候选人执行限速打招呼；
   * 任何打招呼动作均先写审计日志并检查当日上限，超限自动停止。

---

## 5. 数据模型与状态机设计

相较于纯 JSON 文件，采用 **SQLite（`data/autoboss.db`）+ 本地原始快照目录** 能在零运维成本下获得事务安全、多岗位隔离与灵活统计能力。

### 5.1 候选人生命周期状态机

```mermaid
stateDiagram-v2
    [*] --> COLLECTED: CDP 抓包入库并去重
    COLLECTED --> L1_REJECTED: 未通过规则硬过滤
    COLLECTED --> L1_PASSED: 通过规则硬过滤
    L1_PASSED --> L2_LOW: L2 初筛未达阈值
    L1_PASSED --> L2_SHORTLISTED: L2 达标且进入 Top K
    L2_SHORTLISTED --> L3_REVIEWED: 完成详情抓取与精评
    L3_REVIEWED --> APPROVED: 人工复核通过
    L3_REVIEWED --> REJECTED: 人工复核淘汰
    APPROVED --> GREETED: 已限速发送打招呼
    APPROVED --> SKIPPED: 暂缓联系
```

### 5.2 核心数据表概要

| 表名 | 核心字段 | 用途 |
| :--- | :--- | :--- |
| `jobs` | `job_id (PK)`, `title`, `profile_hash`, `profile_yaml`, `created_at` | 管理多个并行招聘岗位及配置快照 |
| `runs` | `run_id (PK)`, `job_id`, `started_at`, `ended_at`, `status`, `stats_json`, `token_usage_json` | 记录每次抓取筛选的漏斗统计、断点状态与成本 |
| `candidates` | `expect_id (PK)`, `job_id`, `name_masked`, `salary_k_min`, `salary_k_max`, `years`, `education`, `active_status`, `summary_json`, `detail_json`, `share_url`, `screenshot_paths`, `state`, `first_seen_at`, `updated_at` | 候选人主数据与状态机流转（支持按 `expect_id` 去重） |
| `evaluations` | `eval_id (PK)`, `expect_id`, `job_id`, `stage (L1/L2/L3)`, `model`, `score`, `tier`, `result_json`, `reject_reason`, `created_at` | 分阶段保留所有规则与 AI 评估依据，方便回溯调优 Prompt |
| `actions` | `action_id (PK)`, `expect_id`, `job_id`, `action_type (SEARCH/DETAIL_VIEW/GREET)`, `status`, `payload_json`, `created_at` | 审计日志，并直接驱动每日风控配额计数 |

---

## 6. 建议代码仓库结构

推荐在项目根目录 `AutoBoss/` 下按职责清晰分层，确保「采集源（BOSS 端）、AI 筛选引擎、存储、报告与 MCP 暴露」解耦：

```text
AutoBoss/
├── docs/
│   └── resume-screening-workflow-design.md   # 本方案文档
├── config/
│   ├── profile.example.yaml                  # 岗位筛选画像模板
│   └── settings.example.yaml                 # 模型配置、CDP 端口、风控全局默认
├── src/
│   └── autoboss/
│       ├── __init__.py
│       ├── cli.py                            # CLI 入口（setup-chrome/check/run/report/approve）
│       ├── config.py                         # YAML 解析与 Pydantic 校验
│       ├── cdp/
│       │   ├── launcher.py                   # 独立 Chrome Profile 启动与 no_proxy 处理
│       │   ├── client.py                     # 轻量原生 CDP WebSocket 客户端
│       │   └── network_sniffer.py            # Network 域被动响应拦截器
│       ├── collector/
│       │   ├── base.py                       # 采集器抽象接口（预留多平台扩展）
│       │   ├── boss_recruiter.py             # BOSS 招聘端多词搜索、滚动抓包、详情/Canvas 截图
│       │   ├── boss_market.py                # 可选：求职端同类 JD 市场调研与词频统计
│       │   └── rate_limiter.py               # 随机延时、冷却控制与风控熔断器
│       ├── screener/
│       │   ├── l1_rules.py                   # L1 确定性规则引擎
│       │   ├── l2_text_llm.py                # L2 批量文本初筛（含 PII 脱敏选项）
│       │   ├── l3_deep_review.py             # L3 结构化详情 / Canvas 视觉多模态精评
│       │   └── llm_client.py                 # 统一 LLM 适配层（OpenAI 兼容 / Gemini / 本地 Ollama）
│       ├── storage/
│       │   ├── db.py                         # SQLite 连接与建表迁移
│       │   └── repository.py                 # 候选人/评估/配额 CRUD 与去重逻辑
│       ├── reporter/
│       │   ├── markdown_report.py            # Markdown 决策看板生成
│       │   └── csv_exporter.py               # CSV 宽表导出
│       └── mcp_server/
│           └── server.py                     # FastMCP 服务：查询进度、复核、确认后打招呼
├── data/                                     # 全部 .gitignore（本地私有数据）
│   ├── autoboss.db
│   ├── chrome_profile/
│   ├── raw/
│   ├── screenshots/
│   └── reports/
├── tests/
└── pyproject.toml
```

---

## 7. 风控、隐私与成本预算

### 7.1 风控防护矩阵
* **连接指纹最小化**：不注入 webdriver 标记，直接连接用户手工登录的本机 Chrome CDP。
* **节奏拟人化**：所有翻页、换词、打开详情均采用截断正态/均匀随机延时，禁止并发多 Tab 狂刷同一账号。
* **硬配额保护**：通过 `actions` 表实时统计近 24 小时 `DETAIL_VIEW` 与 `GREET` 次数，触顶即停。
* **熔断优先于重试**：遇到登录失效、风控滑块或接口异常码，绝不死循环重试，立即落盘当前游标并退出等待人工介入。

### 7.2 隐私合规与数据安全
* **本地目录隔离**：`data/` 目录强制加入 `.gitignore`，禁止意外提交候选人简历、截图或登录态 Cookie。
* **送审前脱敏（可选开启）**：调用外部云端 LLM 前，正则抹除手机号、微信号、邮箱、真实姓名（替换为 `Candidate_#042`），仅在本地报告渲染阶段回填标识。
* **生命周期清理**：提供 `autoboss purge --older-than 14d` 命令，一键清理过期简历截图与原始抓包快照。

### 7.3 典型单次运行成本与耗时估算
以单次运行扫描 **200 名候选人** 为例（假设去重后 150 名新增）：

| 阶段 | 处理人数 | 耗时估算 | 模型开销估算 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| **Phase 2 列表采集** | 200 人（约 4~5 个词） | 5~8 分钟 | 0 | 含词间冷却与随机滚动延时 |
| **L1 规则硬过滤** | 150 → 80 人 | < 1 秒 | 0 | 淘汰薪资超预算/不活跃/年限不符 |
| **L2 文本批量初筛** | 80 → 15 人 | 20~40 秒 | 约 60k~100k 文本 Token | 使用轻量模型，成本极低（约几毛钱人民币级别） |
| **L3 详情与视觉精评** | 15 人 | 4~6 分钟 | 约 15 张图 + 30k 文本 Token | 仅 Top 15 点开详情，详情点击量降低 90% |
| **合计** | 产出 15 份精评 + 报告 | **约 10~15 分钟** | **比全量截图直传省 80%+** | 节奏安全、可无人看守跑完采集与筛选 |

---

## 8. 分阶段落地路线图

| 阶段 | 周期建议 | 核心交付物 | 验收标准（Definition of Done） |
| :--- | :--- | :--- | :--- |
| **M1：采集与初筛闭环（MVP）** | 2~3 天 | 工程骨架、`launcher` + `cdp` 被动抓包、SQLite 去重库、L1 规则 + L2 文本初筛、Markdown/CSV 报告 | 能稳定采集指定岗位 50+ 候选人，自动去重并输出分级初筛报告；遇异常可断点续跑 |
| **M2：Top-N 精读与视觉兜底** | 2~3 天 | L3 详情页低频打开、详情接口抓取 + Canvas 截图多模态 OCR 精评、面试追问与破冰话术生成 | Top 10 候选人能输出完整核对报告，即使简历为 Canvas 渲染也能准确提取关键项目经历 |
| **M3：MCP 协同与市场校准** | 2~3 天 | FastMCP Server（查询/复核/人工确认后限速打招呼）、可选求职端 JD 市场校准脚本、通知推送（可选飞书/企微 Webhook） | 可直接在 AI 客户端对话中查看漏斗、审阅 Top 候选人并按限额安全发起打招呼 |

---

## 9. 动手前需确认的 4 个关键决策

在进入 M1 编码前，建议先拍板以下 4 项选型：

1. **开发起点**：
   * **方案 A（推荐）**：在 `AutoBoss/` 按本文档第 6 节从零搭建干净模块化架构（参考两项目思想，代码可控、无历史包袱）；
   * **方案 B**：直接 `git clone` `Snseam/boss-zhipin-mcp` 做二次开发，在其上替换采集层并增加三级漏斗。
2. **模型选型与隐私策略**：
   * 优先接入哪家 LLM（例如 Gemini API、DeepSeek / OpenAI 兼容接口，还是本地 Ollama/vLLM 私有模型）？是否默认开启送审前 PII 脱敏？
3. **采集通道范围**：
   * 首期聚焦 **BOSS 直聘招聘端**，是否需要从 M1 就预留**本地 PDF/Word 简历目录导入**或**其他招聘平台**的统一接口？
4. **触达与触发方式**：
   * 首期「只筛不发消息（纯出报告 + 分享链接）」，还是同步落地「人工审批后自动限速打招呼」？触发方式是手动 CLI/MCP 对话，还是需要定时任务 + 飞书/企微日报推送？
