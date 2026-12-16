"""Starlette routes for the NIKA Remote daemon."""

from __future__ import annotations

import hmac
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from nika.engine_protocol import ATTEMPT_FENCED_HEADER, ENGINE_TOKEN_HEADER
from nika.remote.artifacts import pack_session_dir
from nika.remote.config import REMOTE_TOKEN_HEADER, daemon_token
from nika.remote.engines import EngineHost, EngineNotFound
from nika.remote.handlers import (
    handle_artifacts,
    handle_close_session,
    handle_env_start,
    handle_failure_inject,
    handle_fault_artifact,
    handle_get_session,
    handle_list_sessions,
    handle_mcp_attach,
    handle_mcp_detach,
    handle_schedule,
    handle_session_containers,
    handle_session_log,
    handle_session_rebind,
    handle_session_verify,
    handle_symptom,
    handle_symptom_baseline,
)
from nika.remote.protocol import (
    FOLLOWED_LOGS,
    EngineStartRequest,
    EnvStartRequest,
    ErrorBody,
    FailureInjectRequest,
    HealthResponse,
    McpAttachRequest,
    SchedulePrepareRequest,
    SessionCloseRequest,
    SessionRebindRequest,
    SessionVerifyRequest,
)


def _error_response(exc: BaseException, *, status: int = 400) -> JSONResponse:
    return JSONResponse(
        ErrorBody(error=str(exc), error_type=type(exc).__name__).model_dump(),
        status_code=status,
    )


async def health(_request: Request) -> JSONResponse:
    from nika.runtime.shared.host_info import local_host_info

    host = await run_in_threadpool(local_host_info)
    return JSONResponse(
        HealthResponse(docker=host.docker, kernel=host.kernel).model_dump()
    )


async def session_schedule(request: Request) -> JSONResponse:
    operation = request.path_params["operation"]
    if (request.method == "GET") != (operation == "status"):
        return JSONResponse({"error": "Method not allowed"}, status_code=405)
    try:
        body = (
            SchedulePrepareRequest.model_validate(await request.json())
            if operation == "prepare"
            else None
        )
        result = await run_in_threadpool(
            handle_schedule, request.path_params["session_id"], operation, body
        )
        return JSONResponse(result)
    except FileNotFoundError as exc:
        return _error_response(exc, status=404)
    except Exception as exc:  # noqa: BLE001
        return _error_response(exc, status=400)


async def env_start(request: Request) -> JSONResponse:
    try:
        body = EnvStartRequest.model_validate(await request.json())
        result = await run_in_threadpool(handle_env_start, body)
        return JSONResponse(result.model_dump())
    except Exception as exc:  # noqa: BLE001 - map to HTTP error
        return _error_response(exc, status=400)


async def failure_inject(request: Request) -> JSONResponse:
    try:
        body = FailureInjectRequest.model_validate(await request.json())
        result = await run_in_threadpool(handle_failure_inject, body)
        return JSONResponse(result.model_dump())
    except Exception as exc:  # noqa: BLE001
        return _error_response(exc, status=400)


async def fault_artifact(request: Request) -> JSONResponse:
    try:
        result = await run_in_threadpool(
            handle_fault_artifact, request.path_params["session_id"]
        )
        return JSONResponse(result)
    except FileNotFoundError as exc:
        return _error_response(exc, status=404)
    except Exception as exc:  # noqa: BLE001
        return _error_response(exc, status=400)


async def symptom_baseline(request: Request) -> JSONResponse:
    try:
        result = await run_in_threadpool(
            handle_symptom_baseline,
            request.path_params["session_id"],
            await request.json(),
        )
        return JSONResponse(result)
    except Exception as exc:  # noqa: BLE001
        return _error_response(exc, status=400)


async def symptom(request: Request) -> JSONResponse:
    try:
        result = await run_in_threadpool(
            handle_symptom, request.path_params["session_id"], await request.json()
        )
        return JSONResponse(result)
    except FileNotFoundError as exc:
        return _error_response(exc, status=404)
    except Exception as exc:  # noqa: BLE001
        return _error_response(exc, status=400)


async def mcp_attach(request: Request) -> JSONResponse:
    session_id = request.path_params["session_id"]
    try:
        raw = await request.json()
        body = McpAttachRequest.model_validate(raw or {})
        result = await run_in_threadpool(handle_mcp_attach, session_id, body)
        return JSONResponse(result.model_dump())
    except Exception as exc:  # noqa: BLE001
        return _error_response(exc, status=400)


async def mcp_detach(request: Request) -> JSONResponse:
    session_id = request.path_params["session_id"]
    try:
        await run_in_threadpool(handle_mcp_detach, session_id)
        return JSONResponse({"ok": True, "session_id": session_id})
    except Exception as exc:  # noqa: BLE001
        return _error_response(exc, status=400)


async def session_close(request: Request) -> JSONResponse:
    session_id = request.path_params["session_id"]
    try:
        raw = await request.json()
        body = SessionCloseRequest.model_validate(raw or {})
        await run_in_threadpool(
            handle_close_session,
            session_id,
            undeploy=body.undeploy,
            stop_all=False,
            expected_agent_session_id=body.agent_session_id,
        )
        return JSONResponse({"ok": True, "session_id": session_id})
    except Exception as exc:  # noqa: BLE001
        return _error_response(exc, status=400)


async def sessions_wipe(request: Request) -> JSONResponse:
    try:
        raw = await request.json()
        body = SessionCloseRequest.model_validate(raw or {})
        await run_in_threadpool(
            handle_close_session, None, undeploy=body.undeploy, stop_all=True
        )
        return JSONResponse({"ok": True, "wiped": True})
    except Exception as exc:  # noqa: BLE001
        return _error_response(exc, status=400)


async def sessions_list(request: Request) -> JSONResponse:
    try:
        running_only = request.query_params.get("running_only", "true").lower() in {
            "1",
            "true",
            "yes",
        }
        sessions = await run_in_threadpool(
            handle_list_sessions, running_only=running_only
        )
        return JSONResponse({"sessions": sessions})
    except Exception as exc:  # noqa: BLE001
        return _error_response(exc, status=400)


async def session_get(request: Request) -> JSONResponse:
    session_id = request.path_params["session_id"]
    try:
        return JSONResponse(await run_in_threadpool(handle_get_session, session_id))
    except FileNotFoundError as exc:
        return _error_response(exc, status=404)
    except Exception as exc:  # noqa: BLE001
        return _error_response(exc, status=400)


async def session_containers(request: Request) -> JSONResponse:
    session_id = request.path_params["session_id"]
    try:
        result = await run_in_threadpool(handle_session_containers, session_id)
        return JSONResponse(result.model_dump())
    except FileNotFoundError as exc:
        return _error_response(exc, status=404)
    except Exception as exc:  # noqa: BLE001
        return _error_response(exc, status=400)


async def session_artifacts(request: Request) -> Response:
    session_id = request.path_params["session_id"]
    try:
        payload = await run_in_threadpool(
            handle_artifacts, session_id, request.query_params.get("agent_session_id")
        )
        return Response(
            payload,
            media_type="application/gzip",
            headers={
                "Content-Disposition": f'attachment; filename="{session_id}.tar.gz"'
            },
        )
    except FileNotFoundError as exc:
        return _error_response(exc, status=404)
    except Exception as exc:  # noqa: BLE001
        return _error_response(exc, status=400)


async def session_log(request: Request) -> JSONResponse:
    session_id = request.path_params["session_id"]
    try:
        offset = int(request.query_params.get("offset", "0"))
        result = await run_in_threadpool(
            handle_session_log, session_id, request.path_params["name"], offset
        )
        return JSONResponse(result.model_dump())
    except FileNotFoundError as exc:
        return _error_response(exc, status=404)
    except Exception as exc:  # noqa: BLE001
        return _error_response(exc, status=400)


async def session_rebind(request: Request) -> JSONResponse:
    session_id = request.path_params["session_id"]
    try:
        body = SessionRebindRequest.model_validate(await request.json())
        result = await run_in_threadpool(handle_session_rebind, session_id, body)
        return JSONResponse(result.model_dump())
    except FileNotFoundError as exc:
        return _error_response(exc, status=404)
    except Exception as exc:  # noqa: BLE001
        return _error_response(exc, status=400)


async def session_verify(request: Request) -> JSONResponse:
    session_id = request.path_params["session_id"]
    try:
        body = SessionVerifyRequest.model_validate_json(await request.body() or b"{}")
        return JSONResponse(
            await run_in_threadpool(
                handle_session_verify,
                session_id,
                initial_baseline=body.initial_baseline,
            )
        )
    except FileNotFoundError as exc:
        return _error_response(exc, status=404)
    except Exception as exc:  # noqa: BLE001
        return _error_response(exc, status=400)


_Handler = Callable[[Request], Awaitable[Response]]


# The only route without the token: a liveness probe that returns no session data.
_OPEN_PATHS = frozenset({"/health"})


class _RequireToken:
    """Refuse every request but ``/health`` that lacks the lab host's token.

    Lab nodes and agent sandboxes may reach the daemon's port; without the
    token they get no session, its files, or its ground truth.
    """

    def __init__(self, app: ASGIApp, token: str | None) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] not in _OPEN_PATHS:
            # Resolved on the first guarded request, so building the app does
            # not create a token file.
            self.token = self.token or daemon_token()
            expected = self.token.encode()
            presented = Headers(scope=scope).get(REMOTE_TOKEN_HEADER, "").encode()
            if not hmac.compare_digest(presented, expected):
                response = JSONResponse(
                    ErrorBody(error="invalid NIKA Remote token").model_dump(),
                    status_code=401,
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _engine_routes(engines: EngineHost) -> list[Route]:
    """Routes that run benchmark engines for agent hosts."""

    def guarded(handler: _Handler) -> _Handler:
        async def route(request: Request) -> Response:
            try:
                return await handler(request)
            except EngineNotFound as exc:
                return _error_response(exc, status=404)
            except FileNotFoundError as exc:
                return _error_response(exc, status=404)
            except Exception as exc:  # noqa: BLE001 - map to HTTP error
                return _error_response(exc, status=400)

        return route

    async def start(request: Request) -> Response:
        body = EngineStartRequest.model_validate(await request.json())
        result = await run_in_threadpool(engines.start, body)
        return JSONResponse(result.model_dump())

    async def lease(request: Request) -> Response:
        engine_id = request.path_params["engine_id"]
        await run_in_threadpool(engines.get, engine_id)
        return JSONResponse({"engine_id": engine_id, "lease_sec": engines.lease_sec})

    async def stop(request: Request) -> Response:
        engine_id = request.path_params["engine_id"]
        await run_in_threadpool(engines.stop, engine_id)
        return JSONResponse({"ok": True, "engine_id": engine_id})

    async def lifecycle(request: Request) -> Response:
        params = request.path_params
        status, raw = await run_in_threadpool(
            engines.forward,
            params["engine_id"],
            f"{params['version']}/{params['operation']}",
            await request.body(),
            request.headers.get(ENGINE_TOKEN_HEADER, ""),
        )
        return Response(
            raw,
            status_code=status,
            media_type="application/json",
            headers={ATTEMPT_FENCED_HEADER: "1"},
        )

    def read_trial(request: Request, reader):
        return engines.read_trial(
            request.path_params["engine_id"],
            request.query_params["trial_dir"],
            request.query_params.get("agent_session_id"),
            reader,
        )

    async def files(request: Request) -> Response:
        payload = await run_in_threadpool(read_trial, request, pack_session_dir)
        return Response(payload, media_type="application/gzip")

    async def log(request: Request) -> Response:

        from nika.remote.handlers import read_log_chunk

        name = request.path_params["name"]
        if name not in FOLLOWED_LOGS:
            raise ValueError(f"Log {name!r} cannot be followed")
        offset = int(request.query_params.get("offset", "0"))
        chunk = await run_in_threadpool(
            read_trial, request, lambda path: read_log_chunk(path / name, offset)
        )
        return JSONResponse(chunk.model_dump())

    prefix = "/v1/engines"
    return [
        Route(prefix, guarded(start), methods=["POST"]),
        Route(f"{prefix}/{{engine_id}}/lease", guarded(lease), methods=["POST"]),
        Route(f"{prefix}/{{engine_id}}/stop", guarded(stop), methods=["POST"]),
        Route(f"{prefix}/{{engine_id}}/files", guarded(files), methods=["GET"]),
        Route(f"{prefix}/{{engine_id}}/logs/{{name}}", guarded(log), methods=["GET"]),
        Route(
            f"{prefix}/{{engine_id}}/{{version}}/{{operation}}",
            guarded(lifecycle),
            methods=["POST"],
        ),
    ]


def create_remote_app(
    *, engines: EngineHost | None = None, token: str | None = None
) -> Starlette:
    """Build the remote daemon ASGI application.

    Every route but ``/health`` requires the lab host's token (*token*, by
    default ``daemon_token()``).
    """
    engines = EngineHost() if engines is None else engines
    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/v1/env/start", env_start, methods=["POST"]),
        Route("/v1/failure/inject", failure_inject, methods=["POST"]),
        Route(
            "/v1/sessions/{session_id}/schedule/{operation}",
            session_schedule,
            methods=["GET", "POST"],
        ),
        Route(
            "/v1/sessions/{session_id}/fault-artifact",
            fault_artifact,
            methods=["GET"],
        ),
        Route(
            "/v1/sessions/{session_id}/symptom/baseline",
            symptom_baseline,
            methods=["POST"],
        ),
        Route("/v1/sessions/{session_id}/symptom", symptom, methods=["POST"]),
        Route("/v1/sessions", sessions_list, methods=["GET"]),
        Route("/v1/sessions/wipe", sessions_wipe, methods=["POST"]),
        Route("/v1/sessions/{session_id}", session_get, methods=["GET"]),
        Route("/v1/sessions/{session_id}/close", session_close, methods=["POST"]),
        Route("/v1/sessions/{session_id}/rebind", session_rebind, methods=["POST"]),
        Route("/v1/sessions/{session_id}/verify", session_verify, methods=["POST"]),
        Route(
            "/v1/sessions/{session_id}/logs/{name}",
            session_log,
            methods=["GET"],
        ),
        Route(
            "/v1/sessions/{session_id}/containers",
            session_containers,
            methods=["GET"],
        ),
        Route("/v1/sessions/{session_id}/mcp/attach", mcp_attach, methods=["POST"]),
        Route("/v1/sessions/{session_id}/mcp/detach", mcp_detach, methods=["POST"]),
        Route(
            "/v1/sessions/{session_id}/artifacts",
            session_artifacts,
            methods=["GET"],
        ),
        *_engine_routes(engines),
    ]

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        yield
        # Engines exit with this process; tear their trials down first.
        await run_in_threadpool(engines.stop_all)

    return Starlette(
        routes=routes,
        lifespan=lifespan,
        middleware=[Middleware(_RequireToken, token=token)],
    )
