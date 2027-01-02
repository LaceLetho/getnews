# Analyze Workflow Reference

The analyze workflow is the primary way to trigger cryptocurrency news analysis via HTTP API. This reference documents the three-step async pattern: create job, poll status, fetch result.

## Authentication

All analyze endpoints require Bearer token authentication:

```
Authorization: Bearer <API_KEY>
```

The `API_KEY` is configured via the `API_KEY` environment variable on the server. Requests without a valid token receive HTTP 401.

## Overview

The analyze workflow follows an asynchronous pattern:

1. **Create**: POST to `/analyze` with `hours` and `user_id` to enqueue a job
2. **Poll**: GET `/analyze/{job_id}` to check status until completion
3. **Fetch**: GET `/analyze/{job_id}/result` to retrieve the download Markdown document

The initial POST returns immediately with job metadata. It does not return the analysis report. You must poll and fetch separately.

HTTP `/analyze` returns the same time-ordered download document that Telegram attaches as a file. Telegram chat reports also list news items from earliest to latest without category headings. Each chat item footer is `time | surprise_score | source links | tick`. Chat reports do not include hourly return lines or the download-document footer notes.

## Creating an Analysis Job

### Endpoint

```
POST /analyze
```

### Required Parameters

| Field | Type | Constraints | Description |
|-------|------|-------------|-------------|
| `hours` | integer | `> 0` | Analysis time window in hours. Values below server minimum return HTTP 400. Values above maximum are capped to the configured limit (default 24h) and the response includes a `warning` field. |
| `user_id` | string | `^[A-Za-z0-9_-]{1,128}$` | Requesting user identifier. Server trims whitespace before validation. |

### Example Request

```bash
curl -X POST "https://news.tradao.xyz/analyze" \
  -H "Authorization: Bearer ${API_KEY}" \
  -H "Content-Type: application/json" \
  -d '{"hours": 1, "user_id": "my_agent_01"}'
```

### Success Response (HTTP 202 Accepted)

```json
{
  "success": true,
  "job_id": "analyze_job_2f205899562a4104868384e65f81c8c1",
  "status": "queued",
  "time_window_hours": 1,
  "status_url": "/analyze/analyze_job_2f205899562a4104868384e65f81c8c1",
  "result_url": "/analyze/analyze_job_2f205899562a4104868384e65f81c8c1/result",
  "warning": null
}
```

Response headers include:

- `Location`: Path to status endpoint
- `Retry-After`: Recommended polling interval in seconds (typically 5)

### Validation Errors

| Condition | HTTP Status | Notes |
|-----------|-------------|-------|
| Missing `user_id` | 422 | FastAPI validation error with field location |
| Invalid `user_id` (spaces, punctuation, non-ASCII, >128 chars) | 422 | Must match `^[A-Za-z0-9_-]{1,128}$` |
| `hours <= 0` | 422 | Positive integer required |
| `hours` below server minimum | 400 | Configurable minimum (default 1) |

Example validation error:

```json
{
  "detail": [
    {
      "type": "missing",
      "loc": ["body", "user_id"],
      "msg": "Field required",
      "input": {"hours": 1}
    }
  ]
}
```

## Polling Job Status

### Endpoint

```
GET /analyze/{job_id}
```

### Example Request

```bash
curl -H "Authorization: Bearer ${API_KEY}" \
  "https://news.tradao.xyz/analyze/analyze_job_2f205899562a4104868384e65f81c8c1"
```

### Response Fields

| Field | Type | Description |
|-------|------|-------------|
| `success` | boolean | `true` only when `status` is `completed` |
| `job_id` | string | The job identifier |
| `status` | string | Current job state (see Job States below) |
| `time_window_hours` | integer | Hours requested (after server caps applied) |
| `created_at` | string (ISO 8601) | Job creation timestamp |
| `started_at` | string (ISO 8601) or null | When execution began |
| `completed_at` | string (ISO 8601) or null | When execution finished |
| `items_processed` | integer | Number of news items analyzed |
| `error` | string or null | Error message if failed |
| `result_available` | boolean | `true` when status is `completed` or `failed` |

### Response Examples

**Running job:**

```json
{
  "success": false,
  "job_id": "analyze_job_2f205899562a4104868384e65f81c8c1",
  "status": "running",
  "time_window_hours": 1,
  "created_at": "2026-03-28T12:00:00+00:00",
  "started_at": "2026-03-28T12:00:03+00:00",
  "completed_at": null,
  "items_processed": 0,
  "error": null,
  "result_available": false
}
```

Note: `success: false` during `running` or `queued` states is expected. Use the `status` field as the source of truth, not the `success` boolean.

**Completed job:**

```json
{
  "success": true,
  "job_id": "analyze_job_2f205899562a4104868384e65f81c8c1",
  "status": "completed",
  "time_window_hours": 1,
  "created_at": "2026-03-28T12:00:00+00:00",
  "started_at": "2026-03-28T12:00:03+00:00",
  "completed_at": "2026-03-28T12:01:15+00:00",
  "items_processed": 25,
  "error": null,
  "result_available": true
}
```

## Fetching the Result

### Endpoint

```
GET /analyze/{job_id}/result
```

### Example Request

```bash
curl -H "Authorization: Bearer ${API_KEY}" \
  "https://news.tradao.xyz/analyze/analyze_job_2f205899562a4104868384e65f81c8c1/result"
```

### Behavior by Job State

| Job State | HTTP Status | Response |
|-----------|-------------|----------|
| `queued` or `running` | 200 | Job metadata with empty `report` |
| `completed` | 200 | Full result with Markdown `report` |
| `failed` | 200 | Job metadata with `error` field set |
| Job not found | 404 | Error detail |

### Response Fields

| Field | Type | Description |
|-------|------|-------------|
| `success` | boolean | `true` only when job completed successfully |
| `job_id` | string | The job identifier |
| `status` | string | Final job state |
| `report` | string | Download Markdown document with time-ordered news and compact hourly return lines (empty if not completed). Older stored jobs without `document_content` fall back to the chat report. |
| `items_processed` | integer | Number of news items analyzed |
| `time_window_hours` | integer | Hours analyzed |
| `error` | string or null | Error message if job failed |

### Completed Result Example

```json
{
  "success": true,
  "job_id": "analyze_job_2f205899562a4104868384e65f81c8c1",
  "status": "completed",
  "report": "12月30日13:00|虚拟币|BTC+0.42%|ETH-0.18%|HYPE-1.20%\n12月30日13:02|*某条消息标题*\n正文\n12月30日13:02|example\n\n---\n\n报告中的时区是北京时间（UTC+8）\n报告中的标的涨跌幅是 1 小时内的涨跌幅",
  "items_processed": 25,
  "time_window_hours": 1,
  "error": null
}
```

## Download Document and Hourly Returns

The HTTP `report` field is the download document. Telegram chat reports stay unchanged.

News items are listed from earliest to latest. After analysis filtering, unique ticks are collected and hourly close-to-close returns are fetched. Compact hourly lines are interleaved with the news at each bar close time, shown in UTC+8:

```text
12月30日13:00|虚拟币|BTC+0.42%|ETH-0.18%|HYPE-1.20%
12月30日13:02|*某条消息标题*
正文
12月30日13:02|example
12月30日14:00|虚拟币|BTC-0.11%|ETH+0.05%
12月30日14:00|股票|NVDA-1.05%|0700.HK+0.15%
```

Hourly-line rules:

- Hourly returns close on the clock hour (`HH:00`) so every tick shares the same rows
- Crypto ticks and stock ticks that share a close time are written on separate labeled lines
- Within each asset-class line, ticks keep the collected tick order
- A tick with no return at that hour is omitted
- At the same timestamp, hourly lines are written before the news item, with crypto before stocks
- Percentages keep two decimal places; positive values include a leading `+`
- Each news footer still omits the tick list

The download document ends with footer notes in the same `---` style as the model section:

```text
---

报告中的时区是北京时间（UTC+8）
报告中的标的涨跌幅是 1 小时内的涨跌幅
```

The timezone line is always present. The hourly-return line is omitted when the document has no hourly return lines. Telegram chat reports do not include these notes.

If hourly market data cannot be fetched, the download document still contains the news items. Telegram continues to send the chat report and attaches this download file.

## Job States

Jobs progress through the following states:

| State | Description | Terminal |
|-------|-------------|----------|
| `queued` | Job created, waiting for execution slot | No |
| `running` | Actively analyzing news items | No |
| `completed` | Analysis finished successfully | Yes |
| `failed` | Analysis failed with error | Yes |

State transitions: `queued` -> `running` -> (`completed` or `failed`)

## Complete Workflow Example

```bash
#!/bin/bash

API_KEY="your-api-key"
BASE_URL="https://news.tradao.xyz"
USER_ID="my_agent_01"

# 1. Create the job
CREATE_RESPONSE=$(curl -sS -X POST "${BASE_URL}/analyze" \
  -H "Authorization: Bearer ${API_KEY}" \
  -H "Content-Type: application/json" \
  -d "{\"hours\":1,\"user_id\":\"${USER_ID}\"}")

JOB_ID=$(echo "${CREATE_RESPONSE}" | sed -n 's/.*"job_id":"\([^"]*\)".*/\1/p')
echo "Created job: ${JOB_ID}"

# 2. Poll until completion
while true; do
  STATUS_RESPONSE=$(curl -sS \
    -H "Authorization: Bearer ${API_KEY}" \
    "${BASE_URL}/analyze/${JOB_ID}")

  STATUS=$(echo "${STATUS_RESPONSE}" | sed -n 's/.*"status":"\([^"]*\)".*/\1/p')
  echo "Status: ${STATUS}"

  if [ "${STATUS}" = "completed" ]; then
    # 3. Fetch the result
    curl -sS \
      -H "Authorization: Bearer ${API_KEY}" \
      "${BASE_URL}/analyze/${JOB_ID}/result"
    break
  fi

  if [ "${STATUS}" = "failed" ]; then
    echo "Job failed"
    exit 1
  fi

  sleep 5
done
```

## Key Gotchas

1. **The initial POST does not return the report**: Always poll status and fetch result separately. The 202 response only confirms job acceptance.

2. **Hours is required**: Unlike the Telegram `/analyze` command which can auto-calculate a time window, the HTTP API requires explicit `hours` in every request.

3. **User ID has strict validation**: Must be 1-128 characters, alphanumeric plus underscores and hyphens only. No spaces, no special characters, no Unicode.

4. **Success field semantics**: The `success` boolean in status and result responses reflects job completion state, not HTTP success. It is `false` while the job is `queued` or `running`. Check the `status` field for the actual job state.

5. **HTTP 202 means accepted**: On the create endpoint, 202 means "accepted and processing". The result endpoint always returns HTTP 200 (with an empty `report` field while the job is still running). Note: some older documentation may mention 202 for the result endpoint, but the current implementation returns 200 for all job states; 404 is only returned when the job ID does not exist.

6. **Header case sensitivity**: Cloudflare and some proxies lowercase header names. The `Location` and `Retry-After` headers may appear as `location` and `retry-after`.

7. **Hours capping**: If you request more hours than the server allows (`max_analysis_window_hours`, default 24), the request succeeds but `time_window_hours` in the response reflects the capped value, not your original request. A `warning` field in the response describes the truncation when it occurs.

8. **User isolation**: Each `user_id` has isolated deduplication context. Deduplication uses titles from that user's earlier reports whose results were first fetched between 48 hours ago and the start of the current analysis window. Reports fetched inside the current window are ignored, so their items can be reported again. Different users do not share context.

9. **HTTP report is the download document**: `GET /analyze/{job_id}/result` returns the interleaved download Markdown. Telegram chat reports stay unchanged. Jobs stored before `document_content` existed still return `report_content`.

## Updating

Keep this reference aligned with:

- `crypto_news_analyzer/api_server.py` for endpoint implementation details
- `crypto_news_analyzer/domain/models.py` for `JobStatus` enum values
- `tests/news/test_api_server.py` for contract test coverage

When the live API behavior diverges from this document, the code and tests take precedence.
