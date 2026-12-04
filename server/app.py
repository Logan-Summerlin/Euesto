from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterable
from contextlib import asynccontextmanager
from typing import Any, TypeVar

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from shared.permissions import new_permission_rule
from shared.requests import (
    MAX_WORKSPACE_CONFIG_BYTES,
    WORKSPACE_CONFIG_KEYS,
    AgentRunRequest,
    ChatRequest,
)
from shared.responses import ErrorResponse
from shared.tools import PublicationReceipt

from .auth import GatewaySecurityMiddleware
from .config import GatewayConfig
from .logging_config import configure_logging
from .openrouter.errors import ProviderError
from .service import GatewayService, GatewayServiceError, utc_now

MAX_SELECTED_PATHS = 10_000
T = TypeVar("T")


def create_app(
    config: GatewayConfig | None = None, service: GatewayService | None = None
) -> Starlette:
    configure_logging()
    resolved_config = config or GatewayConfig.from_environment()
    resolved_service = service or GatewayService(resolved_config)

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        yield
        await resolved_service.close()

    run = "/v1/runs/{run_id:str}"
    rule = "/v1/permissions/{rule_id:str}"
    workspace = "/v1/workspaces/{workspace_id:str}"
    routes = [
        Route("/health", _health, methods=["GET"]),
        Route("/v1/status", _status, methods=["GET"]),
        Route("/v1/session/openrouter-key", _session_key, methods=["PUT", "DELETE"]),
        Route("/v1/models", _models, methods=["GET"]),
        Route("/v1/models/refresh", _models, methods=["POST"]),
        Route("/v1/chat/stream", _chat_stream, methods=["POST"]),
        Route("/v1/runs", _create_run, methods=["POST"]),
        Route(run, _run_status, methods=["GET"]),
        Route(f"{run}/events", _run_events, methods=["GET"]),
        Route(f"{run}/cancel", _cancel_run, methods=["POST"]),
        Route(f"{run}/pause", _pause_run, methods=["POST"]),
        Route(f"{run}/resume", _resume_run, methods=["POST"]),
        Route(f"{run}/messages", _steer_run, methods=["POST"]),
        Route(f"{run}/approvals/{{approval_id:str}}", _resolve_approval, methods=["POST"]),
        Route("/v1/permissions", _permission_rules, methods=["GET", "POST"]),
        Route("/v1/notices/{notice_id:str}/acknowledge", _acknowledge_notice, methods=["POST"]),
        Route(rule, _delete_permission_rule, methods=["DELETE"]),
        Route(f"{rule}/enabled", _set_permission_rule_enabled, methods=["PUT"]),
        Route(f"{workspace}/config", _workspace_config, methods=["GET", "PUT"]),
        Route(f"{workspace}/staging/inspect", _inspect_staging, methods=["GET"]),
        Route(f"{workspace}/staging/discard", _discard_staging, methods=["POST"]),
        Route(f"{workspace}/staging/mark-published", _mark_staging_published, methods=["POST"]),
        Route(f"{workspace}/staging/manifest", _publication_batch, methods=["POST"]),
        Route(f"{workspace}/staging/rebase", _rebase_staging, methods=["POST"]),
        Route(f"{workspace}/staging/publication", _staged_publication, methods=["POST"]),
        Route(f"{workspace}/staging/review", _review_staging, methods=["POST"]),
        Route(f"{workspace}/checks/{{name:str}}/run", _run_check, methods=["POST"]),
    ]
    app = Starlette(
        routes=routes,
        lifespan=lifespan,
        exception_handlers={GatewayServiceError: _service_error},
    )
    app.state.gateway = resolved_service
    app.add_middleware(GatewaySecurityMiddleware, config=resolved_config)
    return app


async def _health(_request: Request) -> Response:
    return JSONResponse({"status": "ok"})


async def _status(request: Request) -> Response:
    return JSONResponse(_service(request).status().to_dict())


async def _session_key(request: Request) -> Response:
    service = _service(request)
    if request.method == "DELETE":
        service.clear_client_key()
        return Response(status_code=204)
    data = await _body(request, "request.invalid_json")
    service.configure_client_key(str(data.get("api_key") or ""))
    return JSONResponse({"configured": True})


async def _models(request: Request) -> Response:
    """The cached catalog (GET), or a fresh one (POST to the refresh route)."""
    try:
        models, fetched_at = await _service(request).get_models(
            refresh=request.method == "POST"
        )
    except ProviderError as exc:
        return _error(exc.code, str(exc), retryable=exc.retryable, status=503)
    return JSONResponse({"data": models, "fetched_at": fetched_at})


async def _chat_stream(request: Request) -> Response:
    code = "request.invalid_chat"
    chat = _parse(code, ChatRequest.from_dict, await _body(request, code))
    run_id = await _service(request).start_chat(chat)
    return StreamingResponse(
        _sse(_service(request), run_id, 0),
        media_type="text/event-stream",
        headers={"X-Run-ID": run_id, "Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


async def _create_run(request: Request) -> Response:
    code = "request.invalid_agent"
    agent = _parse(code, AgentRunRequest.from_dict, await _body(request, code))
    run_id = await _service(request).start_agent(agent)
    return JSONResponse(
        {"run_id": run_id, "events_url": f"/v1/runs/{run_id}/events"}, status_code=202
    )


async def _run_status(request: Request) -> Response:
    run = _service(request).journal.get_run(request.path_params["run_id"])
    return JSONResponse(run) if run else _error("run.not_found", "Run not found.", status=404)


async def _run_events(request: Request) -> Response:
    run_id = request.path_params["run_id"]
    try:
        after_id = int(request.headers.get("last-event-id", "0"))
    except ValueError:
        return _error(
            "request.invalid_event_id", "Last-Event-ID must be an integer.", status=400
        )
    if _service(request).journal.get_run(run_id) is None:
        return _error("run.not_found", "Run not found.", status=404)
    return StreamingResponse(
        _sse(_service(request), run_id, max(0, after_id)),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


async def _cancel_run(request: Request) -> Response:
    if not await _service(request).cancel(request.path_params["run_id"]):
        return _error("run.not_found", "Run not found.", status=404)
    return JSONResponse({"cancel_requested": True}, status_code=202)


async def _pause_run(request: Request) -> Response:
    if not _service(request).pause(request.path_params["run_id"]):
        return _error(
            "run.not_pauseable", "Run is not an active Plan or Agent session.", status=409
        )
    return JSONResponse({"pause_requested": True}, status_code=202)


async def _resume_run(request: Request) -> Response:
    code = "request.invalid_resume"
    data = await _body(request, code, {"new_budget"}, optional=True)
    if not isinstance(data.get("new_budget", False), bool):
        raise _invalid(code, "new_budget must be a boolean")
    existing = _service(request).journal.events_after(request.path_params["run_id"])
    after_event_id = existing[-1].event_id if existing else 0
    resumed = await _service(request).resume_agent(
        request.path_params["run_id"], new_budget=bool(data.get("new_budget", False))
    )
    return JSONResponse(
        {"resumed": resumed, "after_event_id": after_event_id},
        status_code=202 if resumed else 200,
    )


async def _steer_run(request: Request) -> Response:
    code = "request.invalid_steering"
    data = await _body(request, code, {"content"})
    if not isinstance(data.get("content"), str):
        raise _invalid(code, "Steering needs exactly one text field: content")
    await _service(request).steer(request.path_params["run_id"], data["content"])
    return JSONResponse({"queued": True}, status_code=202)


async def _acknowledge_notice(request: Request) -> Response:
    if not _service(request).journal.acknowledge_notice(request.path_params["notice_id"]):
        return _error("notice.not_found", "Notice not found.", status=404)
    return JSONResponse({"acknowledged": True})


async def _resolve_approval(request: Request) -> Response:
    data = await _body(request, "request.invalid_json")
    found = _service(request).resolve_approval(
        request.path_params["run_id"],
        request.path_params["approval_id"],
        str(data.get("decision") or ""),
    )
    if not found:
        return _error("approval.not_found", "Approval is no longer pending.", status=404)
    return JSONResponse({"resolved": True})


async def _permission_rules(request: Request) -> Response:
    if request.method == "POST":
        return await _create_permission_rule(request)
    workspace = request.query_params.get("workspace_id", "")
    if not workspace:
        return _error("workspace.required", "workspace_id is required.", status=422)
    return JSONResponse(
        {
            "rules": [
                rule.to_dict()
                for rule in _service(request).journal.permission_rules(
                    workspace, include_disabled=True
                )
            ]
        }
    )


async def _create_permission_rule(request: Request) -> Response:
    code = "request.invalid_rule"
    data = await _body(request, code)
    workspace = data.get("workspace_id")
    if not isinstance(workspace, str) or not workspace:
        raise _invalid(code, "workspace_id is required")
    rule = _parse(
        code, lambda value: new_permission_rule(str(uuid.uuid4()), workspace, value), data
    )
    _service(request).journal.save_permission_rule(rule)
    return JSONResponse({"rule": rule.to_dict()}, status_code=201)


async def _delete_permission_rule(request: Request) -> Response:
    if not _service(request).journal.delete_permission_rule(request.path_params["rule_id"]):
        return _error("rule.not_found", "Permission rule not found.", status=404)
    return Response(status_code=204)


async def _set_permission_rule_enabled(request: Request) -> Response:
    enabled = (await _body(request, "request.invalid_rule")).get("enabled")
    if not isinstance(enabled, bool):
        raise _invalid("request.invalid_rule", "enabled must be a boolean")
    if not _service(request).journal.set_permission_rule_enabled(
        request.path_params["rule_id"], enabled
    ):
        return _error("rule.not_found", "Permission rule not found.", status=404)
    return JSONResponse({"enabled": enabled})


async def _workspace_config(request: Request) -> Response:
    workspace_id = request.path_params["workspace_id"]
    if request.method == "GET":
        return JSONResponse(
            {"config": _service(request).journal.load_workspace_config(workspace_id)}
        )
    code = "request.invalid_workspace_config"
    data = await _body(request, code, WORKSPACE_CONFIG_KEYS)
    if len(repr(data).encode("utf-8")) > MAX_WORKSPACE_CONFIG_BYTES:
        raise _invalid(code, "Workspace configuration is oversized")
    _service(request).journal.save_workspace_config(workspace_id, data, utc_now())
    return JSONResponse({"config": data})


async def _discard_staging(request: Request) -> Response:
    workspace_id = request.path_params["workspace_id"]
    return JSONResponse(await _service(request).discard_staging(workspace_id))


async def _mark_staging_published(request: Request) -> Response:
    workspace_id = request.path_params["workspace_id"]
    code = "request.invalid_staging_manifest"
    receipt = _parse(code, PublicationReceipt.from_dict, await _body(request, code))
    return JSONResponse(await _service(request).mark_staging_published(workspace_id, receipt))


async def _publication_batch(request: Request) -> Response:
    workspace_id = request.path_params["workspace_id"]
    code = "request.invalid_publication_batch"
    data = await _body(request, code, {"run_id", "publication_id", "batch_index", "paths"})
    paths = _paths(code, data.get("paths"))
    batch_index = data.get("batch_index")
    if isinstance(batch_index, bool) or not isinstance(batch_index, int) or batch_index < 2:
        raise _invalid(code, "batch_index must be an integer of at least 2")
    run_id = str(data.get("run_id") or "")
    publication_id = str(data.get("publication_id") or "")
    if not run_id or not publication_id:
        raise _invalid(code, "run_id and publication_id are required")
    manifest = await _service(request).publication_batch(
        workspace_id, run_id, publication_id, batch_index, paths
    )
    return JSONResponse(manifest.to_dict())


async def _staged_publication(request: Request) -> Response:
    workspace_id = request.path_params["workspace_id"]
    code = "request.invalid_publication"
    paths = _paths(code, (await _body(request, code, {"paths"})).get("paths"))
    manifest = await _service(request).staged_publication(workspace_id, paths)
    return JSONResponse(manifest.to_dict())


async def _review_staging(request: Request) -> Response:
    workspace_id = request.path_params["workspace_id"]
    data = await _body(
        request, "request.invalid_review", {"paths", "cursor", "max_results"}, optional=True
    )
    return JSONResponse(await _service(request).review_staging(workspace_id, data))


async def _run_check(request: Request) -> Response:
    workspace_id = request.path_params["workspace_id"]
    return JSONResponse(
        await _service(request).run_check(workspace_id, request.path_params["name"])
    )


def _paths(code: str, value: object) -> list[str] | None:
    if value is None:
        return None
    if (
        not isinstance(value, list)
        or not value
        or len(value) > MAX_SELECTED_PATHS
        or not all(isinstance(item, str) and item for item in value)
    ):
        raise _invalid(code, "paths must be a non-empty list of workspace paths")
    return value


async def _rebase_staging(request: Request) -> Response:
    workspace_id = request.path_params["workspace_id"]
    code = "request.invalid_rebase"
    data = await _body(request, code, {"keep_staged", "take_host"}, optional=True)
    resolutions = {name: data.get(name) or [] for name in ("keep_staged", "take_host")}
    if not all(
        isinstance(paths, list) and all(isinstance(path, str) for path in paths)
        for paths in resolutions.values()
    ):
        raise _invalid(code, "keep_staged and take_host must be lists of paths")
    return JSONResponse(await _service(request).rebase_staging(workspace_id, **resolutions))


async def _inspect_staging(request: Request) -> Response:
    workspace_id = request.path_params["workspace_id"]
    return JSONResponse(await _service(request).inspect_staging(workspace_id))


async def _sse(service: GatewayService, run_id: str, after_id: int):
    async for event in service.events(run_id, after_id):
        if event is None:
            yield ": keep-alive\n\n"
            continue
        data = json.dumps(event.to_dict(), separators=(",", ":"), ensure_ascii=False)
        yield f"id: {event.event_id}\nevent: {event.type}\ndata: {data}\n\n"


async def _body(
    request: Request,
    code: str,
    allowed: Iterable[str] | None = None,
    *,
    optional: bool = False,
) -> dict[str, Any]:
    """The request's JSON object body. Invalid JSON, another JSON type, or a field outside
    ``allowed`` is a 422 ``code`` error; an ``optional`` body may be empty."""
    if optional and not await request.body():
        return {}
    try:
        value = await request.json()
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise _invalid(code, "Request body must be valid JSON") from exc
    if not isinstance(value, dict):
        raise _invalid(code, "Request body must be an object")
    unknown = set(value) - set(allowed) if allowed is not None else set()
    if unknown:
        raise _invalid(code, "Unknown fields: " + ", ".join(sorted(map(str, unknown))))
    return value


def _parse(code: str, parse: Callable[[dict[str, Any]], T], data: dict[str, Any]) -> T:
    """Build a protocol object from a request body; a malformed one is a 422 ``code`` error."""
    try:
        return parse(data)
    except (KeyError, TypeError, ValueError) as exc:
        raise _invalid(code, str(exc)) from exc


def _invalid(code: str, message: str) -> GatewayServiceError:
    return GatewayServiceError(code, message, status=422)


def _service(request: Request) -> GatewayService:
    return request.app.state.gateway


async def _service_error(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, GatewayServiceError)
    return _error(exc.code, str(exc), retryable=exc.retryable, status=exc.status)


def _error(
    code: str, message: str, *, retryable: bool = False, status: int = 400
) -> JSONResponse:
    return JSONResponse(ErrorResponse(code, message, retryable).to_dict(), status_code=status)
