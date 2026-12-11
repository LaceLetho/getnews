"""On-demand reads of the analysis service LLM request log."""

from __future__ import annotations

from typing import Any, Mapping, Optional

import httpx

DEFAULT_ANALYSIS_SERVICE_URL = "https://news.tradao.xyz"
LOG_FETCH_TIMEOUT_SECONDS = 15.0


class AnalysisLlmLogError(Exception):
    """The console could not read the analysis LLM log."""


class AnalysisLlmLogClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        transport: Optional[httpx.BaseTransport] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._transport = transport

    def fetch(self, date: Optional[str] = None) -> Mapping[str, Any]:
        params = {"date": date} if date else None
        try:
            with httpx.Client(
                transport=self._transport, timeout=LOG_FETCH_TIMEOUT_SECONDS
            ) as client:
                response = client.get(
                    f"{self.base_url}/llm-request-logs",
                    params=params,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                )
        except httpx.TimeoutException as exc:
            raise AnalysisLlmLogError("读取 LLM 日志超时") from exc
        except httpx.HTTPError as exc:
            raise AnalysisLlmLogError("无法连接 analysis 服务") from exc
        if response.status_code == 401:
            raise AnalysisLlmLogError("analysis 拒绝了 API Key")
        if response.status_code >= 400:
            raise AnalysisLlmLogError(f"analysis 返回 {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise AnalysisLlmLogError("analysis 返回的 LLM 日志不是 JSON") from exc
        if not isinstance(payload, dict):
            raise AnalysisLlmLogError("analysis 返回的 LLM 日志不是 JSON")
        return payload


def build_analysis_llm_log_client_from_env(env: Mapping[str, str]) -> AnalysisLlmLogClient:
    api_key = str(env.get("API_KEY") or "").strip()
    if not api_key:
        raise AnalysisLlmLogError("未配置 API_KEY，无法读取 analysis 的 LLM 日志")
    base_url = str(env.get("ANALYSIS_SERVICE_URL") or DEFAULT_ANALYSIS_SERVICE_URL).strip()
    return AnalysisLlmLogClient(base_url, api_key)
