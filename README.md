# 真英雄量化 · hero-quant

<p align="center">
  <b>自然语言 → 行情 → 回测 → 报告</b><br />
  单机可部署的投研 Agent
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/FastAPI-0.104+-009688" alt="FastAPI" />
  <img src="https://img.shields.io/badge/React-19-61DAFB?logo=react" alt="React 19" />
  <img src="https://img.shields.io/badge/Docker-单机可部署-2496ED?logo=docker" alt="Docker" />
  <img src="https://img.shields.io/badge/License-MIT-yellow" alt="MIT" />
</p>

## 目录

- [项目简介](#项目简介)
- [核心能力](#核心能力)
- [架构](#架构)
- [快速开始](#快速开始)
- [前端开发](#前端开发)
- [部署](#部署)
- [配置](#配置)
- [API](#api)
- [开发与测试](#开发与测试)
- [安全与合规](#安全与合规)
- [文档](#文档)
- [许可证](#许可证)

## 项目简介

hero-quant 是一个单机可部署的量化投研 Agent。输入一句自然语言，例如「600519.SH 近一月等权回测」，系统会自动获取行情、做时点（PIT）校验、执行回测，并产出 `positions.csv` / `fills.csv` / `metrics.json` / `tearsheet.html`，同时留下数据来源与工具调用的完整记录。

设计上坚持三条原则：

- **可审计**：每根 bar 都带 `provenance{source, unit}`，每次工具调用都进审计与 trace，治理账本可校验。
- **不假装成功**：依赖缺失、模型降级、数据合成等情形一律在响应中标注 `degraded`，不返回看似正常的假结果。
- **单机可跑**：一个后端进程 + 一份前端构建产物即可运行，Docker Compose 一条命令拉起。

技术栈：后端 FastAPI + LangChain + pandas/duckdb/pyarrow，前端 React 19 + Vite + Zustand + Tailwind + ECharts，存储侧 PostgreSQL / Redis 按需接入。

## 核心能力

| 模块 | 能力 |
|---|---|
| 投研闭环 | 一句话完成「取行情 → PIT 校验 → 回测 → 产出报告 + 证据账本」 |
| 数据层 | 运行时接入 Tencent（A 股，`board_lots`）与 Yahoo（美股，`shares`）；另有 16 源白名单作为契约枚举，供校验与扩展使用；`provenance{source, unit}` 全链路透传 |
| 回测 | PIT 约束 `weights_on ≤ price_date`；拒单非正价格与混币种；按换手计费；支持多标的权重与基准对比；输出月度热力图 tearsheet |
| Agent | 状态机覆盖迭代上限、token 预算、截断、用户中止、重试与熔断、工具审计、Grounding、上下文折叠、trace 侧车；可选 LangGraph `StateGraph`（plan → execute → verify）研究流程 |
| 工具 | 18 个注册工具：行情 7、回测 5、指标 5、相关性 1，统一用 `@tool` 声明参数、输出契约与并发安全性 |
| 指标库 | SMA / EMA / RSI（Wilder） / Bollinger / MACD / 最大回撤，纯 pandas 实现 |
| 记忆 | 文件 + SQLite FTS5 全文检索，可切换 pgvector 向量后端，向量不可用时回退内存并标记 |
| 可观测 | structlog JSON 日志、`X-Request-ID` 全链路贯穿、Prometheus `/metrics`、`trace.jsonl` 侧车（大对象外置） |
| 治理 | 哈希链账本（`seq` / `prev_hash` / `record_hash`，可 `verify()`）+ 幂等去重表 |
| 前端 | 10 个页面（看板、研究、对话、回测、实盘、监控、风控、管理、设置、合规），SSE 流式对话与工具轨迹 |

## 架构

### 问答链路

```mermaid
flowchart TD
    U["浏览器 · React 19 单页应用"]
    A["API 层<br/>鉴权 · 租户限流 · 请求 ID"]
    L["AgentLoop<br/>迭代上限 · token 预算 · 重试"]
    M["LLM 网关<br/>OpenAI 兼容"]
    T["工具注册表<br/>行情 · 回测 · 指标 · 相关性"]
    D["行情与投研数据"]
    G["Grounding<br/>证据校验"]
    X["trace.jsonl<br/>调用轨迹侧车"]
    C["Checkpoint<br/>PostgreSQL / 内存"]

    U -->|"REST / SSE / WebSocket"| A
    A --> L
    L <--> M
    L -->|"工具调用"| T
    T --> D
    L --> G
    L --> X
    L --> C
    L -->|"流式事件"| U
```

### 回测链路

```mermaid
flowchart TD
    Q["回测请求"]
    R["数据源注册表<br/>Tencent · Yahoo"]
    P["PIT 校验<br/>weights_on ≤ price_date"]
    E["回测引擎<br/>换手计费 · 多标的权重"]
    K["绩效指标<br/>收益 · 回撤 · 夏普"]
    O["产物<br/>positions.csv · metrics.json · tearsheet.html"]

    Q --> R --> P --> E --> K --> O
```

### 目录结构

```
hero-quant/
├── src/hero_quant/
│   ├── agent/        # AgentLoop 状态机、上下文折叠、Grounding、trace、重试策略
│   ├── api/          # FastAPI 应用、SSE / WebSocket、鉴权、限流、静态托管
│   ├── data/         # 数据源注册表、loader、PIT 存储、质量校验
│   ├── backtest/     # 回测引擎、绩效指标、PIT 校验
│   ├── quantlib/     # 指标库
│   ├── tools/        # @tool 注册表与工具实现
│   ├── memory/       # 持久记忆（FTS5 + 向量回退）
│   ├── governance/   # 哈希链账本、去重
│   ├── checkpoint/   # Postgres saver / 内存 / emulated 三种模式
│   ├── auth/  billing/  security/  audit/  risk/  runs/
│   └── config/       # 环境变量统一网关
├── frontend/         # Vite + React 19 单页应用
├── db/migrations/    # 数据库迁移，schema 唯一来源
├── migrations/       # 历史迁移，冻结只读
├── deploy/           # 生产部署：compose、Caddy、systemd、监控
├── tests/            # pytest
├── docs/             # 架构、接口契约、审计与运维文档
└── scripts/          # 评测、压测、部署辅助脚本
```

上图只画已接线的主路径；降级路径（无模型密钥、无 PostgreSQL、前端产物缺失）以响应中的 `degraded` 标记与 `/ready` 状态体现。

## 快速开始

**前置条件**：Python 3.11–3.13；Node.js 20+（构建前端时需要）；PostgreSQL 14+、Redis 7 可选，未配置时相关能力显式降级。

### 1. 安装

```bash
uv venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate

# 核心依赖按哈希锁安装
uv pip install --require-hashes -r requirements-lock.txt
# 开发工具与测试依赖
uv pip install -e ".[dev]"

# 按需追加数据源
# uv pip install -e ".[ashare]"      # tushare + akshare
# uv pip install -e ".[us]"          # yfinance
# uv pip install -e ".[crypto]"      # ccxt
```

### 2. 配置

```bash
cp .env.example .env
```

最小可用配置是模型凭据：

```dotenv
HERO_LLM_PROVIDER=openai
HERO_API_KEY=sk-...
HERO_LLM_MODEL=gpt-4o-mini
```

未配置 `HERO_API_KEY` 时，服务进入本地合成模型模式，响应会带 `degraded: true`，用于无密钥演示。

### 3. 启动

```bash
uvicorn hero_quant.api.server:app --host 0.0.0.0 --port 8899
```

- 前端：`http://127.0.0.1:8899`（需已构建 `frontend/dist`）
- 接口文档：`http://127.0.0.1:8899/docs`
- 健康检查：`GET /live`、`GET /ready`、`GET /metrics`

本地调试建议设置 `HERO_ENV=development`：无真实 Redis 时，只有该模式允许 fakeredis 回退，其余环境一律按限流失败处理。

### 4. 验证

```bash
curl "http://127.0.0.1:8899/v1/query?q=回测 600519.SH 近一月等权"
```

## 前端开发

```bash
cd frontend
npm ci
npm run dev          # http://127.0.0.1:5173，接口代理到 8899
npm run build        # 产物 frontend/dist
npm run test:run     # vitest
npm run typecheck    # tsc
```

后端只托管构建产物，不做运行时编译。`frontend/dist` 目录或 `index.html` 缺失时，根路径与 SPA 路由返回 503，响应头 `X-Frontend` 标明缺失原因（`missing` / `index-missing`），并带 `Retry-After`。静态资源（`.js` / `.css` / `.map` / `.png` / `.svg` / `.woff2` 等）仍按 404 返回。

## 部署

### Docker Compose 单机

```bash
cp .env.example .env
# 编辑 .env：至少填写 HERO_PG_USER 与 HERO_PG_PASSWORD
docker compose up --build
```

- 默认复用宿主机已有的 PostgreSQL / Redis，地址由 `HERO_PG_HOST`、`HERO_REDIS_DSN` 指定
- `--profile local-stack` 会额外启动自带的 postgres / redis / temporal；此时需把 `.env` 里的主机名改为 `postgres` / `redis`（compose 的 `environment` 优先级高于 `env_file`）
- 数据持久化：named volumes `hero-runs`、`hero-sessions`、`hero-home`
- 容器硬化：`cap_drop: ALL`、`no-new-privileges`、只读根文件系统、`tmpfs` 挂载 `/tmp`、非 root 用户运行

### 生产部署

Caddy / TLS、systemd、备份与 PITR、蓝绿发布等见 [`deploy/README.md`](deploy/README.md)；生产编排入口为 `deploy/compose/docker-compose.prod.yml`，与开发用的 `docker-compose.yml` 相互独立。

### 数据库迁移

- `db/migrations/NNNN_*.sql` 是 schema 的唯一来源，启动时按序应用；已应用迁移的内容发生变化即视为 drift 并报错
- 仓库根目录的 `migrations/` 是历史迁移，冻结只读，不参与新变更

### 健康检查

- `/live` 判断进程存活；`/ready` 聚合探测 PostgreSQL（checkpoint、billing）与 Redis，全程 5 秒内返回
- 依赖缺失或不可达时 `/ready` 返回 503，并在响应体中给出 `reasons`
- 容器 `HEALTHCHECK` 使用 `/ready`，因此 `healthy` 代表依赖可用，而不仅是进程存活

## 配置

所有环境变量统一由 `src/hero_quant/config/settings.py` 读取，仓库内其他位置不直接访问 `os.environ`。完整清单以 [`.env.example`](.env.example) 为准。

### 模型

| 变量 | 默认值 | 说明 |
|---|---|---|
| `HERO_LLM_PROVIDER` | `openai` | 提供商：`openai` / `deepseek` / `anthropic` 等 |
| `HERO_LLM_MODEL` | `gpt-4o-mini` | 默认模型 |
| `HERO_LLM_MODEL_QUICK` / `HERO_LLM_MODEL_DEEP` | 空（回退 `HERO_LLM_MODEL`） | 快、深两档模型槽位 |
| `HERO_LLM_BASE_URL` | 空（走官方 API） | OpenAI 兼容网关地址，如 `http://localhost:3001/v1`；仅接受 http/https |
| `HERO_API_KEY` | 空 | 模型密钥；缺失时进入合成模式并标记 `degraded` |
| `COHERE_API_KEY` | 空 | Cohere 密钥；缺失仅告警 |
| `HERO_READY_COHERE_FATAL` | `false` | 设为 `true` 时，缺 Cohere 密钥会让 `/ready` 判定降级 |

### 数据

| 变量 | 默认值 | 说明 |
|---|---|---|
| `HERO_DATA_MODE` | `live` | `live` 调用真实行情；`synthetic` 生成合成序列，`provenance.source=synthetic` |
| `HERO_DATA_MARKET` | `CN` | 默认市场 |
| `HERO_BENCHMARK_TICKER` | 空 | 显式基准；留空按标的后缀映射（如 `.NS` → `^NSEI`） |
| `HERO_PIT_ROOT` | `/root/hero-data/pit` | PIT Parquet 数据根目录，必须是仓库外绝对路径；目录不存在或不可写时直接报错，不自动创建 |
| `HERO_DATA_DIR` | `data` | 运行时数据目录：`memory/`（持久记忆）与 `dedup.db`（工具幂等账本） |

### 数据库与缓存

| 变量 | 默认值 | 说明 |
|---|---|---|
| `HERO_PG_HOST` | `localhost` | PostgreSQL 主机；显式 DSN 优先于该变量。`.env.example` 中预置为具体部署机地址 |
| `HERO_PG_USER` / `HERO_PG_PASSWORD` | 空 | 供 compose 渲染 DSN；口令只写入 `.env` |
| `HERO_CHECKPOINT_DSN` | 空（按 `HERO_PG_HOST` 拼装无口令 DSN） | checkpoint 数据源；库名统一为 `heroquant` |
| `HERO_PG_DSN` | 空 | `HERO_CHECKPOINT_DSN` 的兼容别名 |
| `POSTGRES_DSN` / `CHECKPOINT_DSN` / `BILLING_DSN` | 空 | 历史 DSN 变量，仍可识别 |
| `HERO_QUEUE_WORKER_DSN` | 空（回退 checkpoint DSN） | 队列 worker 专用连接，角色 `hero_queue_worker` |
| `HERO_ADMIN_READONLY_DSN` | 空（回退 checkpoint DSN） | 管理后台只读连接，角色 `hero_admin_readonly` |
| `HERO_CHECKPOINT_TTL_SECONDS` | `604800` | checkpoint 过期时间（7 天） |
| `HERO_REDIS_DSN` | 空 | Redis 连接；优先级最高，其次是 `HERO_REDIS_HOST/PORT/PASSWORD/DB`（默认 `6379/0`），再次 `REDIS_URL` |
| `HERO_VECTOR_STORE` / `HERO_VECTOR_ENABLED` / `HERO_VECTOR_DSN` | 空 | 向量后端；`pgvector` / `postgres` / `auto` 时复用 PG，否则回退内存 |
| `HERO_VECTOR_DIM` | `32` | 向量维度，有效范围 8–2048 |
| `HERO_EMBED_PROVIDER` | `offline` | `openai` / `sentence-transformers` / `offline` |

> checkpoint 三种运行模式：配置 DSN 且可达时使用 Postgres saver；未配置时使用内存；配置了但不可达时使用 emulated 桩，并由 `/ready` 如实标记降级。

### 认证与配额

| 变量 | 默认值 | 说明 |
|---|---|---|
| `HERO_AUTH_MODE` | `enforce` | `off` 关闭强制鉴权；`enforce` 要求 Bearer Token（非法值按 `enforce` 处理） |
| `HERO_ENV` | 空 | 设为 `development` 时允许本地回退（如 fakeredis）；其余环境不做回退，直接按限流失败处理 |
| `HERO_OIDC_ISSUER` | 空 | OIDC issuer，如 `https://sso.example.com/realms/hero` |
| `HERO_OIDC_AUDIENCE` | 空 | 期望的 `aud`；与 issuer 同时存在才启用强制鉴权 |
| `HERO_OIDC_JWKS_URL` | 空 | 留空按 Keycloak 约定推导 `{issuer}/protocol/openid-connect/certs` |
| `HERO_OIDC_ALGORITHMS` | `RS256` | 仅接受非对称算法，`none` / `HS256` 一律拒绝 |
| `HERO_OIDC_LEEWAY_SECONDS` | `60` | `exp` / `nbf` / `iat` 校验的时钟偏移容忍（0–600） |
| `HERO_OIDC_JWKS_TTL_SECONDS` | `300` | JWKS 缓存有效期（30–3600） |
| `HERO_TENANT_REQUESTS_PER_MINUTE` | `60` | 租户级滑动窗口限流，超限返回 429 |
| `HERO_TENANT_DAILY_TOKEN_BUDGET` | `2000000` | 租户每日 token 预算（UTC 自然日，`<=0` 表示不限） |

鉴权与配额的行为边界：

- 未配置 OIDC 的环境不会被强制鉴权拦截；配置了但不完整时进程直接启动失败，不会降级放行
- 会话接口按 JWT 中的租户取数，租户未绑定时返回 503，不回退默认租户
- 请求超限返回 429 并带 `Retry-After`；Redis 不可用返回 503（`auth_config_error`），不混同为 429
- 跑完循环才发现超额时仍返回 200，但响应与 SSE 事件会标记 `degraded` 与具体原因

### 计费与定价

| 变量 | 默认值 | 说明 |
|---|---|---|
| `HERO_BILLING_DSN` | 空 | 计费数据源；未配置时计费能力直接不可用，`publish` / `purchase` 抛出 `BillingUnavailable` |
| `HERO_BILLING_ALLOW_SHARED_DB` | `false` | 计费复用 checkpoint 库需显式开启 |
| `HERO_BILLING_ALLOW_MEMORY` | `false` | 允许无 PG 的进程内计费，开启后响应必须带 `degraded` |
| `HERO_PRICING_BACKEND` | `catalog` | `catalog` 使用仓库内价目表；`null` 表示关闭，全部记 `unpriced` 且不写 0 元 |

真实链路跑完会在响应体和 `trace.jsonl` 各记录一份 `llm_cost`（模型、输入/输出 token、费用、是否计价）。目录外模型 `cost_usd` 为空，不用 0 冒充免费；后端未返回 usage 时不估算、不记账，同时标记 `degraded`。

### 可观测

| 变量 | 默认值 | 说明 |
|---|---|---|
| `HERO_OTEL_MODE` | `disabled` | `disabled` / `shared` / `private` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | 空 | OTLP 上报地址 |
| `HERO_TRACE_ENABLED` | 开启 | 设为 `0` / `false` 关闭 trace 落盘 |
| `HERO_TRACE_DIR` | `./traces` | trace 目录，其次回退系统临时目录 |
| `HERO_TRACE_TOOL_RESULT_OFFLOAD` | `50000` | 工具结果超过该字节数时外置到侧车文件 |
| `HERO_TRACE_TEXT_OFFLOAD` | `50000` | 文本字段外置阈值 |
| `HERO_TRACE_PREVIEW` | `500` | 外置后保留的预览长度 |

### 运行时与前端

| 变量 | 默认值 | 说明 |
|---|---|---|
| `HERO_WALL_TIME_BUDGET_SECONDS` | 空（不限） | 单次问答的墙钟预算，超时终止 |
| `FRONTEND_DIST` | 自动探测 | 前端产物目录；显式设置后为唯一来源，路径不存在直接 503，不回退其他候选 |
| `PII_ENCRYPTION_KEY` | 空 | Fernet 密钥，用于 PII 加密；缺失时回退为掩码 |
| `HERO_SECRETS_BACKEND` | `env` | 密钥托管后端；`env` 为当前唯一实现，`vault` / `kms` 已登记但未实现，命中即报错 |

## API

服务启动后可在 `/docs` 查看完整 OpenAPI，契约细节见 [`docs/api-contract.md`](docs/api-contract.md)。

| 分组 | 端点 |
|---|---|
| 健康与观测 | `GET /live`、`GET /ready`、`GET /metrics` |
| 问答 | `GET /v1/query`、`GET /v1/query/stream`（SSE）、`POST /v1/query/ticket` |
| 回测产物 | `GET /v1/backtest/metrics.json`、`positions.csv`、`tearsheet.html`、`drawdowns.json` |
| 会话 | `GET /v1/sessions`、`GET /v1/sessions/{id}`、`POST /v1/sessions/{id}/resume` |
| 追踪与风控 | `GET /v1/trace/events`、`GET /v1/risk/summary`、`WS /ws/trace`、`WS /ws/query` |
| 运维 | `/v1/runs`（队列）、`/v1/admin`（只读后台）、审计相关路由 |

示例：

```bash
curl "http://127.0.0.1:8899/v1/query?q=回测 600519.SH 近一月等权"
curl -N "http://127.0.0.1:8899/v1/query/stream?q=对比 茅台 vs 五粮液 近3月"
```

降级统一约定：任何降级来源（合成模型、checkpoint emulated、模型网关失效等）都会在响应体写入 `degraded: true` 与 `degraded_reason`，多来源以 `; ` 拼接；SSE 通道额外发送 `degraded` 事件，前端以横幅提示。安全响应头由中间件统一注入（`X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`），`X-Request-ID` 贯穿日志与响应。

## 开发与测试

```bash
ruff check src
black src
pytest -q --cov=src/hero_quant --cov-fail-under=50

npm --prefix frontend run test:run
npm --prefix frontend run build
```

- 覆盖率硬门为 50%，配置在 `pyproject.toml`，CI 与之保持一致
- 本地全量测试（含 PostgreSQL 相关用例）使用 `scripts/test_local.sh`；Windows 使用 `scripts/test_local.ps1 -q`，参数原样透传
- 前端路由用例通过临时目录自造 `dist`，对「有产物 / 缺目录 / 缺 index.html」三种状态分别断言，不依赖本机是否构建过
- 端到端用例由 `playwright.config.ts` 注册
- 依赖锁定：`requirements-lock.txt` 为 `uv pip compile --generate-hashes` 产物，CI 以 `--require-hashes` 安装并执行 `pip-audit` 与 `gitleaks` 扫描

## 安全与合规

- **认证**：OIDC + JWT 验签，仅接受非对称算法；令牌缺失返回 401 并带 `WWW-Authenticate`，配置故障返回 503
- **租户隔离**：租户来自 JWT claim，贯穿 checkpoint 线程与会话接口；kill switch 支持按租户 / 模型 / 工具熔断
- **配额**：租户级速率限制与每日 token 预算，口径见上文「认证与配额」
- **数据保护**：PII 字段经 Fernet 加密，密钥缺失时退化为掩码；日志脱敏，密钥不进日志
- **审计**：工具调用以结构化事件落 `api.audit`，治理账本支持完整性校验
- **投资免责**：本项目仅供研究与教育使用，输出不构成投资建议。LLM 存在幻觉与时效局限，回测收益不预示未来表现，交易决策风险由使用者自担。详见 [`docs/COMPLIANCE.md`](docs/COMPLIANCE.md)
- **数据许可**：行情默认使用 `tencent` / `yahoo`；`tushare` / `akshare` / `yfinance` / `ccxt` 需自备许可并遵守各自条款
- **风险揭示**：证券投资涉及市场、流动性与系统风险，可能导致本金损失；单机部署下的网络或模型抖动会导致延迟波动，建议结合 `/metrics` 与日志巡检

## 文档

| 文档 | 内容 |
|---|---|
| [`deploy/README.md`](deploy/README.md) | 生产部署：TLS、systemd、备份、发布流程 |
| [`docs/api-contract.md`](docs/api-contract.md) | 接口契约与字段口径 |
| [`docs/arch/`](docs/arch/) | 架构设计（Agent、数据、记忆等） |
| [`docs/adr/`](docs/adr/) | 架构决策记录 |
| [`docs/runbook.md`](docs/runbook.md) | 运维手册与故障处理 |
| [`docs/local-development.md`](docs/local-development.md) | 本地开发环境说明 |
| [`docs/SECURITY-SECRETS.md`](docs/SECURITY-SECRETS.md) | 密钥管理与轮换 |
| [`docs/COMPLIANCE.md`](docs/COMPLIANCE.md) | 合规说明 |
| [`CHANGELOG.md`](CHANGELOG.md) / [`CONTRIBUTING.md`](CONTRIBUTING.md) | 变更记录与贡献指南 |

## 许可证

MIT
