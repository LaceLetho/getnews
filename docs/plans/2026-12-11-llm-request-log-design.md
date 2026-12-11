# LLM 请求日志设计

analysis 进程把每次真正发给 LLM 服务商的 HTTP 请求，以及服务商返回的响应，写成按天滚动的日志文件。console 在用户打开 LLM 日志页时向 analysis 拉取该文件并展示。

## 记录内容

在 httpx 出口截获，不在各调用点记录传给 SDK 的参数。instructor、工具多轮和 SDK 重试都经过这个出口，因此日志里是服务商收到和返回的内容。

每一条是一对请求和响应：

```
===== 2026-12-11T07:10:00.123456Z POST https://api.x.ai/v1/chat/completions =====
--- request ---
content-type: application/json
authorization: <redacted>

{"model":"grok-3","messages":[...]}
--- response 200 842ms ---
content-type: application/json

{"choices":[...]}
```

- 方法、URL、请求体、响应状态码、响应体按线上内容保存。
- `Authorization`、`Proxy-Authorization`、`api-key`、`x-api-key`，以及 URL query 里的 `api_key`、`apiKey`、`api-key`、`access_token`，写成 `<redacted>`。
- 请求体和响应体保持原文。只有 JSON 里出现上述凭证字段时，才替换该字段。
- HTTP 4xx/5xx 记下状态码和错误 body。连接失败或超时时没有 body，记下异常类型和消息。
- 聊天、市场快照、语义搜索和 embedding 都记。一次重试记一对，因为服务商各收了一次、各回了一次。
- 当前调用都不是流式。若请求体声明 `stream: true`，只记请求和状态，响应体记为未缓冲，避免把流读完。
- 写日志失败不影响 LLM 调用本身。

这些记录不进进程的普通日志，也不进 Railway 标准输出。

## 文件

- 路径默认 `./logs/llm-requests.log`，可用 `LLM_REQUEST_LOG_PATH` 覆盖。
- 按 UTC 零点滚动。当前文件加 6 个按天备份，合计保留 7 天。备份名是 `llm-requests.log.YYYY-MM-DD`。
- `logs/` 已在 `.gitignore` 中。

Railway 上 analysis 的本地磁盘会在重新部署后清空。要让 7 天记录跨部署留下来，给 `crypto-news-analysis` 挂 Volume，并把 `LLM_REQUEST_LOG_PATH` 指到 Volume 里。不挂 Volume 时，当前部署期内的日志仍然可用。

## 读取接口

analysis 的 HTTP 服务增加 `GET /llm-request-logs`，使用现有 Bearer `API_KEY`。

- `date` 缺省为当天 UTC 日期，格式 `YYYY-MM-DD`。格式不对返回 400。
- 合法日期但没有文件时返回空内容，不报错。
- 响应 JSON：`date`、`dates`（新的在前）、`truncated`、`content`。
- `content` 最多为该文件末尾 1 MB，并尽量从一条完整记录的 `=====` 开头对齐。被截断时 `truncated` 为 true。

## console 页面

导航增加「LLM 日志」，路径 `/llm-logs`。

- 只有用户打开页面时，console 才请求 analysis。不后台轮询。
- `ANALYSIS_SERVICE_URL` 缺省为 `https://news.tradao.xyz`。请求带 console 环境里的 `API_KEY`。
- 页面提供日期选择、截断提示和原始文本。analysis 不可达、未配置 `API_KEY`，或返回错误时，显示错误，不展示旧内容。
