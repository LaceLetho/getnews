# Architecture

The package crawls crypto news, manages datasources, and produces analysis reports.

## News flow

```
RSS/X/REST → ContentItem → LLMAnalyzer → ReportGenerator (Markdown)
```

- **Source types:** `rss`, `x`, `rest_api` (`DataSourcePurpose.NEWS`)
- **Primary data models:** `ContentItem`, `AnalysisResult`
- **Primary modules:** `crawlers/`, `analyzers/`, `reporters/`, `semantic_search/`
- **API surfaces:** `POST /analyze`, `POST /semantic-search`, `GET/POST/DELETE /datasources`
- **Telegram commands:** `/news_analyze`, `/news_market`, `/semantic_search`, `/news_tokens`, `/datasource_*`

Semantic search reads `content_items` through pgvector. Hits use `source_domain` `news`.

## Runtime

- `analysis-service`: public HTTP API and Telegram delivery
- `api-only`: HTTP API without the ingestion scheduler
- `ingestion`: news crawling loop
- `embedding-backfill`: one-off embedding backfill for `content_items`

Both long-lived services share one PostgreSQL/pgvector database.
