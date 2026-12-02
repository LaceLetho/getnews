"""On-demand Railway error log reads for the personal console."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

import httpx

RAILWAY_GRAPHQL_URL = "https://backboard.railway.com/graphql/v2"
ANALYSIS_SERVICE_NAME = "crypto-news-analysis"
INGESTION_SERVICE_NAME = "crypto-news-ingestion"
MONITORED_SERVICE_NAMES = (ANALYSIS_SERVICE_NAME, INGESTION_SERVICE_NAME)
LOG_QUERY_TIMEOUT_SECONDS = 8.0
LOG_LINE_LIMIT = 200
ALLOWED_LOG_WINDOWS = (1, 6, 24)

_SERVICE_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_ERROR_SEVERITIES = {"error", "err", "fatal", "critical"}

_PROJECT_SERVICES_QUERY = """
query ProjectServices($id: String!) {
  project(id: $id) {
    services {
      edges {
        node {
          id
          name
        }
      }
    }
  }
}
"""

_ENVIRONMENT_LOGS_QUERY = """
query EnvironmentLogs(
  $environmentId: String!
  $filter: String
  $beforeDate: String
  $afterDate: String
  $beforeLimit: Int
) {
  environmentLogs(
    environmentId: $environmentId
    filter: $filter
    beforeDate: $beforeDate
    afterDate: $afterDate
    beforeLimit: $beforeLimit
  ) {
    timestamp
    message
    severity
    tags {
      serviceId
    }
  }
}
"""


class RailwayLogError(Exception):
    """A log query failed before any lines could be shown."""


@dataclass(frozen=True)
class LogLine:
    timestamp: str
    service_name: str
    severity: str
    message: str


class RailwayLogClient:
    """Fetch error logs once per page view. Callers must not poll this client."""

    def __init__(
        self,
        token: str,
        project_id: str,
        environment_id: str,
        transport: Optional[httpx.BaseTransport] = None,
    ):
        self._token = token
        self._project_id = project_id
        self._environment_id = environment_id
        self._transport = transport
        self._service_ids: Optional[Dict[str, str]] = None

    def fetch_error_logs(
        self,
        hours: int,
        service_name: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> List[LogLine]:
        if hours not in ALLOWED_LOG_WINDOWS:
            raise RailwayLogError("日志时间范围必须是 1、6 或 24 小时")

        selected = _selected_services(service_name)
        service_ids = self._resolve_service_ids()
        missing = [name for name in selected if name not in service_ids]
        if missing:
            raise RailwayLogError("未找到 Railway 服务: " + ", ".join(missing))

        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        start = current - timedelta(hours=hours)
        payload = self._graphql(
            _ENVIRONMENT_LOGS_QUERY,
            {
                "environmentId": self._environment_id,
                "filter": build_error_log_filter(service_ids, selected),
                "beforeDate": _format_timestamp(current),
                "afterDate": _format_timestamp(start),
                "beforeLimit": LOG_LINE_LIMIT,
            },
        )
        lines = parse_environment_logs(payload, service_ids)
        return [line for line in lines if _timestamp_in_window(line.timestamp, start, current)]

    def _resolve_service_ids(self) -> Dict[str, str]:
        if self._service_ids is None:
            payload = self._graphql(_PROJECT_SERVICES_QUERY, {"id": self._project_id})
            self._service_ids = parse_service_ids(payload, MONITORED_SERVICE_NAMES)
        return self._service_ids

    def _graphql(self, query: str, variables: Mapping[str, Any]) -> Dict[str, Any]:
        try:
            with httpx.Client(
                timeout=LOG_QUERY_TIMEOUT_SECONDS,
                transport=self._transport,
                trust_env=False,
            ) as client:
                response = client.post(
                    RAILWAY_GRAPHQL_URL,
                    json={"query": query, "variables": dict(variables)},
                    headers={
                        "Authorization": f"Bearer {self._token}",
                        "Content-Type": "application/json",
                    },
                )
        except httpx.TimeoutException as exc:
            raise RailwayLogError("Railway 日志查询超时") from exc
        except httpx.HTTPError as exc:
            raise RailwayLogError("Railway 日志查询失败") from exc

        if response.status_code in {401, 403}:
            raise RailwayLogError("Railway 拒绝了日志查询，请检查 RAILWAY_API_TOKEN 权限")
        if response.status_code >= 400:
            raise RailwayLogError(f"Railway 日志查询失败（HTTP {response.status_code}）")

        try:
            payload = response.json()
        except ValueError as exc:
            raise RailwayLogError("Railway 返回了无法解析的响应") from exc
        if not isinstance(payload, dict):
            raise RailwayLogError("Railway 返回了无法解析的响应")
        return payload


def build_railway_log_client_from_env(env: Mapping[str, str]) -> RailwayLogClient:
    token = str(env.get("RAILWAY_API_TOKEN") or "").strip()
    if not token:
        raise RailwayLogError("未配置 RAILWAY_API_TOKEN")

    project_id = str(env.get("RAILWAY_PROJECT_ID") or "").strip()
    environment_id = str(env.get("RAILWAY_ENVIRONMENT_ID") or "").strip()
    if not project_id or not environment_id:
        raise RailwayLogError("缺少 RAILWAY_PROJECT_ID 或 RAILWAY_ENVIRONMENT_ID")
    return RailwayLogClient(
        token=token,
        project_id=project_id,
        environment_id=environment_id,
    )


def parse_service_ids(payload: Mapping[str, Any], expected_names: Sequence[str]) -> Dict[str, str]:
    _raise_for_graphql_errors(payload)
    project = (
        (payload.get("data") or {}).get("project")
        if isinstance(payload.get("data"), dict)
        else None
    )
    if not isinstance(project, dict):
        raise RailwayLogError("未找到 Railway 项目")

    services = project.get("services") or {}
    edges = services.get("edges") if isinstance(services, dict) else None
    if not isinstance(edges, list):
        raise RailwayLogError("未找到 Railway 服务")

    found: Dict[str, str] = {}
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        node = edge.get("node")
        if not isinstance(node, dict):
            continue
        name = str(node.get("name") or "")
        service_id = str(node.get("id") or "")
        if name in expected_names and service_id:
            found[name] = service_id

    missing = [name for name in expected_names if name not in found]
    if missing:
        raise RailwayLogError("未找到 Railway 服务: " + ", ".join(missing))
    return found


def parse_environment_logs(
    payload: Mapping[str, Any],
    service_ids: Mapping[str, str],
) -> List[LogLine]:
    _raise_for_graphql_errors(payload)
    data = payload.get("data")
    raw_logs = data.get("environmentLogs") if isinstance(data, dict) else None
    if raw_logs is None:
        raw_logs = []
    if not isinstance(raw_logs, list):
        raise RailwayLogError("Railway 返回了无法解析的日志")

    names_by_id = {service_id: name for name, service_id in service_ids.items()}
    lines: List[LogLine] = []
    for item in raw_logs:
        if not isinstance(item, dict):
            continue
        severity = str(item.get("severity") or "")
        message = format_log_message(str(item.get("message") or ""))
        if not _is_error_line(severity, str(item.get("message") or "")):
            continue
        raw_tags = item.get("tags")
        tags = raw_tags if isinstance(raw_tags, dict) else {}
        service_id = str(tags.get("serviceId") or "")
        lines.append(
            LogLine(
                timestamp=str(item.get("timestamp") or ""),
                service_name=names_by_id.get(service_id, service_id or "unknown"),
                severity=severity or "error",
                message=message,
            )
        )

    lines.sort(key=lambda line: line.timestamp, reverse=True)
    return lines


def build_error_log_filter(service_ids: Mapping[str, str], service_names: Sequence[str]) -> str:
    clauses = []
    for name in service_names:
        service_id = service_ids[name]
        if _SERVICE_ID_RE.fullmatch(service_id) is None:
            raise RailwayLogError("Railway 服务 ID 无效")
        clauses.append(f"@service:{service_id}")
    if len(clauses) == 1:
        service_clause = clauses[0]
    else:
        service_clause = "(" + " OR ".join(clauses) + ")"
    return f"{service_clause} AND @level:error"


def format_log_message(raw_message: str) -> str:
    try:
        parsed = json.loads(raw_message)
    except (TypeError, ValueError):
        return raw_message

    if not isinstance(parsed, dict) or "message" not in parsed:
        return raw_message

    parts = [str(parsed.get("message") or "")]
    exception = parsed.get("exception")
    if exception:
        parts.append(str(exception))
    return "\n".join(part for part in parts if part)


def _selected_services(service_name: Optional[str]) -> Sequence[str]:
    if service_name in (None, "", "all"):
        return MONITORED_SERVICE_NAMES
    if service_name not in MONITORED_SERVICE_NAMES:
        raise RailwayLogError("未知的服务筛选")
    return (service_name,)


def _raise_for_graphql_errors(payload: Mapping[str, Any]) -> None:
    errors = payload.get("errors")
    if not errors:
        return
    message = "Railway 查询失败"
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        raw_message = errors[0].get("message")
        if (
            isinstance(raw_message, str)
            and raw_message.strip()
            and "token" not in raw_message.lower()
        ):
            message = raw_message.strip()
    raise RailwayLogError(message)


def _is_error_line(severity: str, raw_message: str) -> bool:
    normalized = severity.strip().lower()
    if normalized in _ERROR_SEVERITIES:
        return True
    if normalized not in {"", "unknown"}:
        return False
    compact = raw_message.replace(" ", "")
    return '"level":"ERROR"' in compact or '"level":"CRITICAL"' in compact


def _format_timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _timestamp_in_window(timestamp: str, start: datetime, end: datetime) -> bool:
    if not timestamp:
        return True
    try:
        parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return True
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed >= start
