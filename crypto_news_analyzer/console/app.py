"""FastAPI app for the personal monitoring console.

The process does not start schedulers, Telegram, or log polling. Database and
Railway calls happen only while a request is being handled.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from ..datasource_payloads import DataSourcePayloadValidationError
from ..domain.models import DataSourceAlreadyExistsError, DataSourceInUseError
from ..prompt_documents import (
    PromptValidationError,
    UnknownPromptError,
    prompts_directory,
)
from ..watchlist import ALLOWED_MARKETS, WatchlistConflictError, WatchlistValidationError
from .auth import LoginThrottle, passwords_match, session_secret
from .llm_logs import (
    AnalysisLlmLogClient,
    AnalysisLlmLogError,
    build_analysis_llm_log_client_from_env,
)
from .railway_logs import (
    ALLOWED_LOG_WINDOWS,
    ANALYSIS_SERVICE_NAME,
    INGESTION_SERVICE_NAME,
    RailwayLogClient,
    RailwayLogError,
    build_railway_log_client_from_env,
)
from .storage import (
    MARKET_LABELS,
    LazyConsoleStorage,
    draft_items_for_save,
    inspect_watchlist_draft,
    merge_pasted_watchlist_codes,
    parse_watchlist_items_payload,
    watchlist_item_view,
)
from .summary import (
    datasource_public_url,
    format_datasource_description,
    summarize_datasource_config,
)

logger = logging.getLogger(__name__)
PACKAGE_DIR = Path(__file__).resolve().parent
TEMPLATE_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"
PUBLIC_PATHS = {"/health", "/login"}


def create_console_app(
    config_path: str = "./config.jsonc",
    password: str = "",
    *,
    storage: Optional[Any] = None,
    log_client_factory: Optional[Callable[[], RailwayLogClient]] = None,
    llm_log_client_factory: Optional[Callable[[], AnalysisLlmLogClient]] = None,
    prompts_dir: Optional[Path] = None,
) -> FastAPI:
    """Build the console app. An empty password refuses startup."""
    if not str(password or "").strip():
        raise ValueError("CONSOLE_PASSWORD 未设置，拒绝启动 console 服务")

    app = FastAPI(title="Crypto News Console", docs_url=None, redoc_url=None)
    app.state.password = password
    app.state.storage = storage if storage is not None else LazyConsoleStorage(config_path)
    app.state.throttle = LoginThrottle()
    app.state.log_client_factory = log_client_factory or (
        lambda: build_railway_log_client_from_env(os.environ)
    )
    app.state.llm_log_client_factory = llm_log_client_factory or (
        lambda: build_analysis_llm_log_client_from_env(os.environ)
    )
    app.state.prompts_dir = Path(prompts_dir) if prompts_dir is not None else prompts_directory()
    templates = Jinja2Templates(directory=str(TEMPLATE_DIR))

    @app.middleware("http")
    async def require_login(request: Request, call_next):
        path = request.url.path
        if path in PUBLIC_PATHS or path.startswith("/static"):
            response = await call_next(request)
        elif request.session.get("authenticated"):
            response = await call_next(request)
        else:
            response = RedirectResponse("/login", status_code=303)
        response.headers["Cache-Control"] = "no-store"
        return response

    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret(password),
        session_cookie="console_session",
        max_age=60 * 60 * 24 * 7,
        same_site="lax",
        https_only=_secure_cookie(),
    )
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/health")
    async def health_check():
        return {"status": "healthy"}

    @app.get("/login")
    async def login_page(request: Request):
        if request.session.get("authenticated"):
            return RedirectResponse("/", status_code=303)
        return _render(templates, request, "login.html", {"title": "登录", "show_nav": False})

    @app.post("/login")
    async def login_submit(request: Request):
        form = await request.form()
        client_key = request.client.host if request.client else "unknown"
        rejection = app.state.throttle.rejection_message(client_key)
        if rejection:
            return _render(
                templates,
                request,
                "login.html",
                {"title": "登录", "show_nav": False, "error": rejection},
                status_code=429,
            )

        provided = str(form.get("password") or "")
        if not passwords_match(provided, app.state.password):
            app.state.throttle.record_failure(client_key)
            return _render(
                templates,
                request,
                "login.html",
                {"title": "登录", "show_nav": False, "error": "密码不正确"},
                status_code=401,
            )

        app.state.throttle.record_success(client_key)
        request.session["authenticated"] = True
        return RedirectResponse("/", status_code=303)

    @app.post("/logout")
    async def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    @app.get("/")
    async def health_page(request: Request):
        rows, error = app.state.storage.load_source_health(datetime.now(timezone.utc))
        return _render(
            templates,
            request,
            "health.html",
            {
                "title": "爬取状态",
                "show_nav": True,
                "error": error,
                "rows": [_health_view(row) for row in rows],
            },
        )

    @app.get("/datasources")
    async def datasources_page(request: Request):
        return _render_datasources(templates, request, app.state.storage)

    @app.post("/datasources")
    async def create_datasource(request: Request):
        form = await request.form()
        form_values = {key: str(value) for key, value in form.items()}
        try:
            app.state.storage.create_datasource(_payload_from_form(form))
        except (DataSourcePayloadValidationError, DataSourceAlreadyExistsError) as exc:
            return _render_datasources(
                templates,
                request,
                app.state.storage,
                error=str(exc),
                form_values=form_values,
                status_code=409 if isinstance(exc, DataSourceAlreadyExistsError) else 422,
            )
        request.session["flash"] = "数据源已添加"
        return RedirectResponse("/datasources", status_code=303)

    @app.post("/datasources/{datasource_id}/delete")
    async def delete_datasource(datasource_id: str, request: Request):
        try:
            deleted = app.state.storage.delete_datasource(datasource_id)
        except DataSourceInUseError as exc:
            request.session["flash_error"] = str(exc)
            return RedirectResponse("/datasources", status_code=303)
        if not deleted:
            request.session["flash_error"] = "数据源不存在"
        else:
            request.session["flash"] = "数据源已删除"
        return RedirectResponse("/datasources", status_code=303)

    @app.get("/watchlist")
    async def watchlist_page(request: Request):
        return _render_watchlist(templates, request, app.state.storage)

    @app.post("/watchlist")
    async def save_watchlist(request: Request):
        form = await request.form()
        action = str(form.get("action") or "save").strip() or "save"
        version_text = str(form.get("version") or "").strip()
        batch_market = str(form.get("batch_market") or "us").strip().lower() or "us"
        batch_codes = str(form.get("batch_codes") or "")
        try:
            expected_version = int(version_text)
        except (TypeError, ValueError):
            expected_version = 0

        try:
            draft_items = parse_watchlist_items_payload(form.get("items_json"))
        except WatchlistValidationError as exc:
            return _render_watchlist(
                templates,
                request,
                app.state.storage,
                error=str(exc),
                batch_market=batch_market,
                batch_codes=batch_codes,
                status_code=422,
            )

        if action == "batch_add":
            views, item_errors, notes = merge_pasted_watchlist_codes(
                draft_items,
                batch_market,
                batch_codes,
            )
            error = None
            if item_errors:
                error = "有条目未通过校验，草稿已保留"
            return _render_watchlist(
                templates,
                request,
                app.state.storage,
                error=error,
                items=views,
                version=expected_version,
                item_errors=item_errors,
                notes=notes,
                batch_market=batch_market,
                batch_codes="" if not item_errors else batch_codes,
                unsaved=True,
                status_code=422 if item_errors else 200,
            )

        views, item_errors = inspect_watchlist_draft(draft_items)
        if item_errors:
            return _render_watchlist(
                templates,
                request,
                app.state.storage,
                error="有条目未通过校验，草稿已保留",
                items=views,
                version=expected_version,
                item_errors=item_errors,
                batch_market=batch_market,
                batch_codes=batch_codes,
                unsaved=True,
                status_code=422,
            )

        try:
            saved = app.state.storage.save_watchlist(
                expected_version,
                draft_items_for_save(draft_items),
            )
        except WatchlistValidationError as exc:
            views, item_errors = inspect_watchlist_draft(draft_items)
            if not item_errors:
                item_errors = [{"index": None, "id": None, "message": str(exc)}]
            return _render_watchlist(
                templates,
                request,
                app.state.storage,
                error="有条目未通过校验，草稿已保留",
                items=views,
                version=expected_version,
                item_errors=item_errors,
                batch_market=batch_market,
                batch_codes=batch_codes,
                unsaved=True,
                status_code=422,
            )
        except WatchlistConflictError:
            return _render_watchlist(
                templates,
                request,
                app.state.storage,
                error="名单已被其他页面更新，请刷新后再保存",
                items=views,
                version=expected_version,
                batch_market=batch_market,
                batch_codes=batch_codes,
                unsaved=True,
                refresh_required=True,
                status_code=409,
            )
        except Exception as exc:
            logger.error("保存观察名单失败: %s", type(exc).__name__)
            return _render_watchlist(
                templates,
                request,
                app.state.storage,
                error="保存观察名单失败，请稍后重试",
                items=views,
                version=expected_version,
                batch_market=batch_market,
                batch_codes=batch_codes,
                unsaved=True,
                status_code=500,
            )

        request.session["flash"] = f"观察名单已保存（版本 {saved.version}）"
        return RedirectResponse("/watchlist", status_code=303)

    @app.get("/prompts")
    async def prompts_page(request: Request):
        return _render_prompts(templates, request, app)

    @app.post("/prompts/{name}")
    async def save_prompt(name: str, request: Request):
        form = await request.form()
        body = form.get("body")
        text = body if isinstance(body, str) else ""
        try:
            app.state.storage.save_prompt(app.state.prompts_dir, name, text)
        except UnknownPromptError as exc:
            return _render_prompts(templates, request, app, error=str(exc), status_code=404)
        except PromptValidationError as exc:
            return _render_prompts(
                templates,
                request,
                app,
                error=str(exc),
                draft_name=name,
                draft_body=text,
                status_code=422,
            )
        except Exception as exc:
            logger.error("保存提示词失败: %s", type(exc).__name__)
            return _render_prompts(
                templates,
                request,
                app,
                error="保存提示词失败，请稍后重试",
                draft_name=name,
                draft_body=text,
                status_code=500,
            )
        request.session["flash"] = "提示词已保存"
        return RedirectResponse(f"/prompts#prompt-{name}", status_code=303)

    @app.get("/logs")
    async def logs_page(request: Request):
        hours = _parse_hours(request.query_params.get("hours"))
        service = str(request.query_params.get("service") or "all")
        lines = []
        error = None
        try:
            client = app.state.log_client_factory()
            lines = client.fetch_error_logs(hours=hours, service_name=service)
        except RailwayLogError as exc:
            error = str(exc)
        return _render(
            templates,
            request,
            "logs.html",
            {
                "title": "报错日志",
                "show_nav": True,
                "error": error,
                "lines": lines,
                "hours": hours,
                "service": service,
                "services": [
                    ("all", "全部"),
                    (ANALYSIS_SERVICE_NAME, "analysis"),
                    (INGESTION_SERVICE_NAME, "ingestion"),
                ],
                "windows": ALLOWED_LOG_WINDOWS,
            },
        )

    @app.get("/llm-logs")
    async def llm_logs_page(request: Request):
        selected = str(request.query_params.get("date") or "").strip()
        payload: dict[str, Any] = {
            "date": selected,
            "dates": [],
            "truncated": False,
            "content": "",
        }
        error = None
        try:
            fetched = app.state.llm_log_client_factory().fetch(selected or None)
            payload = {
                "date": str(fetched.get("date") or selected),
                "dates": list(fetched.get("dates") or []),
                "truncated": bool(fetched.get("truncated")),
                "content": str(fetched.get("content") or ""),
            }
        except AnalysisLlmLogError as exc:
            error = str(exc)
        dates = list(payload["dates"])
        if payload["date"] and payload["date"] not in dates:
            dates.insert(0, payload["date"])
        return _render(
            templates,
            request,
            "llm_logs.html",
            {
                "title": "LLM 日志",
                "show_nav": True,
                "error": error,
                "date": payload["date"],
                "dates": dates,
                "truncated": payload["truncated"],
                "content": payload["content"],
            },
        )

    return app


def _render(
    templates: Jinja2Templates,
    request: Request,
    name: str,
    context: Dict[str, Any],
    status_code: int = 200,
):
    payload = dict(context)
    payload.setdefault("error", None)
    payload.setdefault("flash", None)
    payload.setdefault("flash_error", None)
    return templates.TemplateResponse(request, name, payload, status_code=status_code)


def _datasource_row(item: Any) -> Dict[str, Any]:
    summary = summarize_datasource_config(item)
    return {
        "id": item.id,
        "name": item.name,
        "source_type": item.source_type,
        "tags": ", ".join(item.tags),
        "url": datasource_public_url(summary),
        "description": format_datasource_description(summary),
    }


def _render_datasources(
    templates: Jinja2Templates,
    request: Request,
    storage: Any,
    error: Optional[str] = None,
    form_values: Optional[Dict[str, str]] = None,
    status_code: int = 200,
):
    datasources = []
    list_error = None
    try:
        datasources = [_datasource_row(item) for item in storage.list_datasources()]
    except Exception:
        list_error = "读取数据源失败，请稍后重试"

    return _render(
        templates,
        request,
        "datasources.html",
        {
            "title": "数据源",
            "show_nav": True,
            "datasources": datasources,
            "list_error": list_error,
            "error": error,
            "form_values": form_values or {},
            "flash": request.session.pop("flash", None),
            "flash_error": request.session.pop("flash_error", None),
        },
        status_code=status_code,
    )


def _watchlist_markets() -> List[Tuple[str, str]]:
    return [(market, MARKET_LABELS.get(market, market)) for market in sorted(ALLOWED_MARKETS)]


def _render_watchlist(
    templates: Jinja2Templates,
    request: Request,
    storage: Any,
    error: Optional[str] = None,
    items: Optional[List[Dict[str, Any]]] = None,
    version: Optional[int] = None,
    item_errors: Optional[List[Dict[str, Any]]] = None,
    notes: Optional[List[str]] = None,
    batch_market: str = "us",
    batch_codes: str = "",
    unsaved: bool = False,
    refresh_required: bool = False,
    status_code: int = 200,
):
    list_error = None
    stored_version = version
    stored_items = items
    if stored_items is None or stored_version is None:
        try:
            document = storage.get_watchlist()
            stored_version = document.version
            stored_items = [watchlist_item_view(item) for item in document.items]
        except Exception as exc:
            logger.error("读取观察名单失败: %s", type(exc).__name__)
            list_error = "读取观察名单失败，请稍后重试"
            stored_version = stored_version or 0
            stored_items = stored_items or []

    return _render(
        templates,
        request,
        "watchlist.html",
        {
            "title": "观察名单",
            "show_nav": True,
            "version": stored_version,
            "items": stored_items,
            "item_errors": item_errors or [],
            "notes": notes or [],
            "markets": _watchlist_markets(),
            "batch_market": batch_market if batch_market in ALLOWED_MARKETS else "us",
            "batch_codes": batch_codes,
            "unsaved": unsaved,
            "refresh_required": refresh_required,
            "list_error": list_error,
            "error": error,
            "flash": request.session.pop("flash", None),
            "flash_error": request.session.pop("flash_error", None),
        },
        status_code=status_code,
    )


def _render_prompts(
    templates: Jinja2Templates,
    request: Request,
    app: FastAPI,
    error: Optional[str] = None,
    draft_name: Optional[str] = None,
    draft_body: Optional[str] = None,
    status_code: int = 200,
):
    prompts: List[Dict[str, Any]] = []
    list_error = None
    try:
        prompts, list_error = app.state.storage.list_prompts(app.state.prompts_dir)
    except Exception as exc:
        logger.error("读取提示词失败: %s", type(exc).__name__)
        list_error = "读取提示词失败，请稍后重试"
    if draft_name is not None and draft_body is not None:
        for item in prompts:
            if item["name"] == draft_name:
                item["body"] = draft_body
    return _render(
        templates,
        request,
        "prompts.html",
        {
            "title": "提示词",
            "show_nav": True,
            "prompts": prompts,
            "list_error": list_error,
            "error": error,
            "flash": request.session.pop("flash", None),
            "flash_error": request.session.pop("flash_error", None),
        },
        status_code=status_code,
    )


def _health_view(row: Any) -> Dict[str, Any]:
    return {
        "source_type": row.source_type,
        "name": row.name,
        "status": row.status,
        "label": row.label,
        "last_attempt_at": _format_time(row.last_attempt_at),
        "last_success_at": _format_time(row.last_success_at),
        "last_error": row.last_error or "—",
        "published_item_count": row.published_item_count,
        "last_ingested_at": _format_time(row.last_ingested_at),
        "attempt_count": row.attempt_count,
        "error_count": row.error_count,
    }


def _format_time(value: Optional[datetime]) -> str:
    if value is None:
        return "—"
    return value.strftime("%Y-%m-%d %H:%M")


def _payload_from_form(form: Any) -> Dict[str, Any]:
    source_type = str(form.get("source_type") or "").strip().lower()
    name = str(form.get("name") or "").strip()
    tags = [part.strip() for part in str(form.get("tags") or "").split(",") if part.strip()]
    if source_type == "rss":
        config: Dict[str, Any] = {
            "name": name,
            "url": str(form.get("rss_url") or "").strip(),
            "description": str(form.get("description") or ""),
        }
    elif source_type == "x":
        config = {
            "name": name,
            "url": str(form.get("x_url") or "").strip(),
            "type": str(form.get("x_type") or "").strip(),
        }
    elif source_type == "rest_api":
        config = {
            "name": name,
            "endpoint": str(form.get("endpoint") or "").strip(),
            "method": str(form.get("method") or "").strip(),
            "headers": _parse_json_object(form.get("headers"), "headers"),
            "params": _parse_json_object(form.get("params"), "params"),
            "response_mapping": {
                "title_field": str(form.get("title_field") or "").strip(),
                "content_field": str(form.get("content_field") or "").strip(),
                "url_field": str(form.get("url_field") or "").strip(),
                "time_field": str(form.get("time_field") or "").strip(),
            },
        }
    else:
        config = {"name": name}

    return {
        "source_type": source_type,
        "name": name,
        "tags": tags,
        "config_payload": config,
    }


def _parse_json_object(raw: Any, field_name: str) -> Dict[str, Any]:
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DataSourcePayloadValidationError(f"{field_name} 必须是 JSON 对象") from exc
    if not isinstance(parsed, dict):
        raise DataSourcePayloadValidationError(f"{field_name} 必须是 JSON 对象")
    return parsed


def _parse_hours(raw: Optional[str]) -> int:
    try:
        hours = int(raw or 6)
    except (TypeError, ValueError):
        return 6
    if hours not in ALLOWED_LOG_WINDOWS:
        return 6
    return hours


def _secure_cookie() -> bool:
    return bool(os.environ.get("RAILWAY_ENVIRONMENT_NAME"))
