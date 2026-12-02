"""Public datasource summaries for the console. Secrets stay out of the page."""

from __future__ import annotations

from typing import Any, Dict
from urllib.parse import urlsplit, urlunsplit

from ..domain.models import DataSource


def summarize_datasource_config(datasource: DataSource) -> Dict[str, Any]:
    payload = dict(getattr(datasource, "config_payload", {}) or {})
    source_type = str(getattr(datasource, "source_type", ""))

    if source_type == "rss":
        return {
            "url": payload.get("url"),
            "description": payload.get("description", ""),
        }

    if source_type == "x":
        return {
            "url": payload.get("url"),
            "type": payload.get("type"),
        }

    if source_type == "rest_api":
        headers = payload.get("headers")
        params = payload.get("params")
        response_mapping = payload.get("response_mapping")
        return {
            "endpoint": _summarize_public_endpoint(payload.get("endpoint")),
            "method": payload.get("method"),
            "response_mapping": (
                dict(response_mapping) if isinstance(response_mapping, dict) else {}
            ),
            "header_count": len(headers) if isinstance(headers, dict) else 0,
            "param_count": len(params) if isinstance(params, dict) else 0,
        }

    return {}


_URL_FIELDS = ("url", "endpoint")


def datasource_public_url(summary: Dict[str, Any]) -> str:
    for key in _URL_FIELDS:
        value = summary.get(key)
        if value not in (None, "", {}, []):
            return str(value)
    return ""


def format_datasource_description(summary: Dict[str, Any]) -> str:
    details = {key: value for key, value in summary.items() if key not in _URL_FIELDS}
    return format_config_summary(details)


def format_config_summary(summary: Dict[str, Any]) -> str:
    parts = []
    for key, value in summary.items():
        if value not in (None, "", {}, []):
            parts.append(f"{key}: {value}")
    return "；".join(parts)


def _summarize_public_endpoint(endpoint: Any) -> Any:
    if endpoint is None:
        return None

    endpoint_text = str(endpoint)
    try:
        parsed = urlsplit(endpoint_text)
    except ValueError:
        return endpoint_text.split("?", 1)[0].split("#", 1)[0]

    netloc = parsed.hostname or ""
    if parsed.port is not None:
        netloc = f"{netloc}:{parsed.port}"
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
