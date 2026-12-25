# AGENTS.md

Guidance for AI coding agents working on the Cryptocurrency News Analyzer project.

## Project Overview

This is a news analysis package (`crypto_news_analyzer`). It crawls RSS, X, and REST sources, stores `ContentItem` records, and produces structured analysis reports.

Semantic search runs over `content_items` with pgvector HNSW.

Current runtime:

- `analysis-service` is the default/public runtime
- `ingestion` crawls news sources and persists normalized content
- PostgreSQL + pgvector is the source of truth
- Legacy API server mode is deprecated and only kept as a compatibility alias to `analysis-service`

Assigned production domain: `news.tradao.xyz`

AI agents should read `docs/AI_ANALYZE_API_GUIDE.md` before using the HTTP analyze API. It documents the required `hours` parameter, Bearer auth, and the async `POST /analyze` -> poll -> result workflow.

## Architecture

This repo is a single package. News crawling, datasource management, and news analysis share PostgreSQL, LLM/embedding infrastructure, and the FastAPI/Telegram surfaces.

| Concern | Surface |
|---|---|
| Purpose | Crawl crypto news and produce structured analysis reports |
| Primary Data Models | ContentItem, AnalysisResult |
| Source Types | rss, x, rest_api |
| API Surfaces | /analyze, /semantic-search, /datasources |
| Telegram Commands | /news_analyze, /news_market, /semantic_search, /datasource_* |
| Primary Modules | crawlers/, analyzers/, reporters/, semantic_search/ |
| Shared Infrastructure | execution_coordinator.py, storage/, config/, models.py, domain/, utils/, PostgreSQL, pgvector, LLM/embedding providers |

Runtime modes: `analysis-service`, `api-only`, `ingestion`, `embedding-backfill`, `console`. All modes share the same codebase and database. `console` is a personal monitoring page with no background work so it can sleep on Railway.

## Agent Boundary Rules

1. **News commands analyze ContentItem records.** `/news_analyze` and `/news_market`, plus their HTTP equivalents, operate on crawled news and produce AnalysisResult and Markdown reports.

2. **Semantic search reads `content_items`.** `/semantic_search` and `POST /semantic-search` return `UnifiedSemanticSearchHit` records with `source_domain` `news` and a news `source_breakdown`.

3. **`ingestion` crawls news sources.** `--mode ingestion` runs the news crawling loop.

4. **Do NOT recommend legacy API runtime names as primary runtime.** Use `analysis-service`, `api-only`, `ingestion`, or `console`.

5. **`console` is the personal monitoring page.** It reads crawl health and manages datasources. It does not crawl, analyze, or poll logs in the background.

## Build/Lint/Test Commands

### 前置检查
在编写代码或运行测试前，先检查以下工具是否已安装。如果缺少任何工具，请立即安装：

- `uv` - Python 包管理和运行工具（必需，替代 pip/python）
- `pytest` - 测试框架
- `black` - 代码格式化
- `mypy` - 类型检查
- `flake8` - 代码风格检查

安装命令示例：
```bash
# 安装 uv (如果未安装)
curl -LsSf https://astral.sh/uv/install.sh | sh

# 使用 uv 安装 Python 开发依赖
uv pip install -e ".[dev]"
```

### 常用命令

```bash
# Install dependencies
uv pip install -e ".[dev]"

# Run all tests
uv run pytest tests/

# Run single test file
uv run pytest tests/test_llm_analyzer.py -v

# Run single test function
uv run pytest tests/test_llm_analyzer.py::test_analyze_content -v

# Run specific test class
uv run pytest tests/test_llm_analyzer.py::TestLLMAnalyzer -v

# Run with coverage
uv run pytest tests/ -v --cov=crypto_news_analyzer

# Run property-based tests
uv run pytest tests/test_data_storage_properties.py -v

# Format code
uv run black crypto_news_analyzer/ tests/

# Type checking
uv run mypy crypto_news_analyzer/

# Linting
uv run flake8 crypto_news_analyzer/
```

## Code Style Guidelines

### Imports
- Standard library first (json, logging, os)
- Third-party next (requests, pydantic)
- Local imports last, use relative imports (from ..models import)
- Group with blank lines between sections

### Formatting
- **Black**: line-length 100, target Python 3.9+
- Use double quotes for strings
- Trailing commas in multi-line structures

### Types
- Use type hints for function parameters and returns
- from typing import List, Dict, Any, Optional, Union
- Use Optional[str] = None for optional params

### Naming
- snake_case for variables, functions
- CamelCase for classes
- UPPER_CASE for constants/env vars
- Private methods: _leading_underscore

### Docstrings
- Module docstrings explain purpose
- Class docstrings describe behavior
- Function docstrings include Args, Returns, Raises

### Error Handling
- Use custom exceptions from utils.errors
- Base exception: CryptoNewsAnalyzerError
- Specific types: NetworkError, AuthError, ConfigError, APIError
- Always log errors with logger = logging.getLogger(__name__)

## Application Commands

```bash
# Install Bird CLI (required for X/Twitter crawling)
npm install -g @laceletho/bird

# Run public analysis service (uses .env file for configuration)
uv run python -m crypto_news_analyzer.main --mode analysis-service

# Run isolated API service
uv run python -m crypto_news_analyzer.main --mode api-only

# Run private ingestion service
uv run python -m crypto_news_analyzer.main --mode ingestion

# Docker build and start
docker build -t crypto-news-analyzer .
docker run -e KIMI_API_KEY=xxx -e GROK_API_KEY=xxx -e API_KEY=xxx crypto-news-analyzer analysis-service
```

Notes:

- Do not document or recommend the legacy API-server runtime mode as primary. It is deprecated.
- Production Railway routing is service-name driven via `docker-entrypoint.sh`.

## Online Debugging & Logs

**Use the `crypto-news-debug` skill for production debugging:**

Load this skill to debug Railway deployments via GraphQL API:
- Check deployment status and logs
- Query environment variables
- Redeploy/restart services
- Filter error logs

```bash
# Load skill: skill crypto-news-debug
```

This skill provides curl commands for Railway GraphQL API debugging without CLI access.

## Architecture

The repository is split-service-first. Railway deploys two long-lived app services that share one PostgreSQL/pgvector database:

- `crypto-news-analysis` -> `analysis-service`
- `crypto-news-ingestion` -> `ingestion`

`api-only` remains available as an isolated API runtime for local or dedicated deployments.

### Module Organization
```
crypto_news_analyzer/
├── main.py                    # Retained runtime entrypoint and mode dispatch
├── execution_coordinator.py   # MainController for analysis-service and ingestion flows
├── api_server.py              # FastAPI app factory and analyze job endpoints
├── models.py                  # Shared data/config/result models
├── config/manager.py          # Env + config.jsonc loading and normalization
├── crawlers/                  # RSS, X/Twitter, and Bird-backed ingestion sources
├── analyzers/                 # LLM analysis pipeline and structured outputs
├── storage/                   # Repository layer for SQLite/Postgres backends and ingestion state
├── reporters/                 # Telegram command/report delivery integrations
└── utils/                     # Logging, errors, time and helper utilities
```

### Data Flow
1. `ingestion` crawls RSS/X/REST sources and persists normalized content
2. `analysis-service` / `api-only` read persisted content by time window
3. Analyzers produce structured analysis results and markdown output
4. `analysis-service` can deliver results via Telegram or HTTP job result endpoints

### Key Patterns
- Factory Pattern: DataSourceFactory
- Repository Pattern: `domain.repositories` + `storage.repositories`
- Structured Output: instructor + Pydantic
- Error Recovery: ErrorRecoveryManager

## Datasource Runtime Behavior

Datasource storage follows a **database-first** model:

- Runtime source-of-truth is the database (`datasources` and `datasource_tags` tables)
- On first startup (when datasource tables are empty), the system bootstraps by importing from `config.jsonc`
- After bootstrap, runtime reads exclusively from the database; edits to `config.jsonc` do not affect runtime behavior
- Use the REST API or Telegram commands to manage datasources at runtime

### Tag Constraints

Datasources support optional tags with the following constraints:
- Maximum 16 unique tags per datasource
- Each tag: maximum 32 characters
- Tags are normalized to lowercase and deduplicated

### REST Datasource Endpoints

All datasource endpoints require Bearer authentication (`Authorization: Bearer <API_KEY>`):

- `POST /datasources` - Create a new datasource (201 on success, 409 on duplicate)
- `GET /datasources` - List all datasources (sorted by type and name)
- `DELETE /datasources/{id}` - Delete a datasource by ID (204 on success, 404 if not found, 409 if datasource is in use)

The list endpoint returns a safe summary that redacts sensitive `rest_api` configuration details.

### Telegram Datasource Commands

Authorized Telegram users can manage datasources via commands:

- `/datasource_list` - Display all configured datasources with enriched metadata
- `/datasource_add {json}` - Add a datasource via JSON payload
- `/datasource_delete <id>` - Delete a datasource by its ID

**Important restriction for `rest_api` datasources via Telegram:**
Telegram commands reject inline authentication secrets. The `rest_api` payload cannot include sensitive tokens in `headers`, `params`, or an `auth` field. Use environment-based authentication on the server instead.

## Configuration

- `config.jsonc` - App config (sources, LLM settings)
- `.env` - Secrets (copy from `.env.template`)
- `docs/RAILWAY_DEPLOYMENT.md` - Current split-service deployment reference
- `migrations/postgresql/README.md` - Postgres cutover/backfill reference

### Shared env vars

- `DATABASE_URL` - shared PostgreSQL/pgvector connection string when `storage.backend=postgres`
- `CONFIG_PATH` - config file path override
- `LOG_LEVEL` - runtime logging verbosity

### `analysis-service` / `api-only`

- `API_KEY` - required Bearer auth secret for the HTTP analyze API
- `API_HOST`, `API_PORT` - API bind address/port
- `KIMI_API_KEY`, `GROK_API_KEY` - LLM provider API keys (provider-specific)

### `analysis-service` only

- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHANNEL_ID`
- `TELEGRAM_AUTHORIZED_USERS`

### `ingestion`

- `EXECUTION_INTERVAL` - crawl loop interval
- `TIME_WINDOW_HOURS` - ingestion time window control
- `X_CT0`, `X_AUTH_TOKEN` - X/Twitter crawl credentials when that source is enabled
- `FILINGS_ENABLED` - filing stage after news crawl; default true
- `EDGAR_IDENTITY` - required SEC User-Agent (`Name email@domain`) when filings are enabled
- `FILING_BACKFILL_DAYS` - first-enable 8-K / Form 4 / Form 144 window; default 90
- `EQUIBLES_API_KEY` - primary earnings-call transcript source
- `ALPHA_VANTAGE_API_KEY` - optional transcript fallback

Ingestion stays LLM-free. `MainController.run_crawl_only()` crawls news, then runs poll → parse → consensus snapshot → earnings compare → risk diff → transcripts. News failure does not skip filings. Filing results are stored in filing tables; this stage does not change `/analyze`, console, or semantic search.

### `console`

- `CONSOLE_PASSWORD` - login password for the personal monitoring page
- `RAILWAY_API_TOKEN` - project token for this environment, sent as `Project-Access-Token` only when the error-log page is opened
- `DATABASE_URL` - shared PostgreSQL/pgvector connection string

## Important Notes

- Always use `uv`, never raw `python` or `pip`
- All datetimes stored in UTC
- Production split-service deployments use a shared PostgreSQL/pgvector database as the source of truth
- Logs in `./logs/`
- Prompts in `./prompts/`
- Use `__post_init__` for dataclass validation
- X/Twitter requires Bird CLI: `npm install -g @laceletho/bird`
- For Railway production debugging, use the `crypto-news-debug` skill instead of guessing deployment state

## Agent skills

### Issue tracker

Issues live in this repo's GitHub Issues (`LaceLetho/getnews`), managed via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default canonical vocabulary: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: one `GLOSSARY.md` plus `docs/adr/` at the repo root. See `docs/agents/domain.md`.
