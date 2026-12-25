"""Starlette app for the local session viewer."""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from nika.inspect.adapters import load_agent_events, load_nika_events
from nika.inspect.catalog import (
    aggregate_benchmark_runs,
    build_session_facets,
    delete_session_result,
    discover_sessions,
    filter_sessions,
    find_session_dir,
    find_session_dirs,
    list_browse_entries,
    list_raw_artifacts,
    list_selectable_roots,
    read_raw_artifact,
    resolve_results_selection,
)
from nika.inspect.live_progress import list_benchmark_progress
from nika.inspect.models import (
    Annotations,
    BenchmarkProgressResponse,
    BrowseResponse,
    ContentSearchResponse,
    LlmStatsResponse,
    ResultsRootOption,
    ResultsRootsResponse,
    SessionListResponse,
    TimelineResponse,
)
from nika.inspect.store import (
    detail_session_dir,
    llm_request_stats,
    load_annotations,
    load_scores,
    save_annotations,
    session_content_hits,
)
from nika.inspect.timeline import build_session_timeline
from nika.utils.session_resolve import AmbiguousSessionError

_WWW_DIST = Path(__file__).resolve().parent / "www" / "dist"

_LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})


def _hostname(value: str | None) -> str | None:
    """Hostname from a ``Host`` header or ``Origin`` URL (IPv6 brackets stripped)."""
    if not value:
        return None
    netloc = value if "://" in value else f"//{value}"
    try:
        return urlsplit(netloc).hostname
    except ValueError:
        return None


def _error(
    message: str, *, status: int = 400, error_type: str = "Error"
) -> JSONResponse:
    return JSONResponse(
        {"error": message, "error_type": error_type},
        status_code=status,
    )


class _SelectionError(Exception):
    """Invalid folder or session selection on an Inspect route."""

    def __init__(self, response: JSONResponse):
        self.response = response


async def _spa_index(_request: Request) -> Response:
    index = _WWW_DIST / "index.html"
    if not index.is_file():
        return _error(
            "Inspect UI assets missing. Build src/nika/inspect/www or reinstall nika.",
            status=503,
            error_type="AssetsMissing",
        )
    return FileResponse(index)


class _InspectHandlers:
    """Bound route handlers and request policy for one Inspect Starlette app."""

    def __init__(self, *, results_root: Path, bind_host: str | None = None) -> None:
        self.base_root = Path(results_root).resolve()
        self.loopback_only = bind_host in _LOOPBACK_HOSTNAMES
        self.remote = bind_host is not None and not self.loopback_only

    async def guard(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        host = _hostname(request.headers.get("host"))
        if self.loopback_only and host not in _LOOPBACK_HOSTNAMES:
            return _error("Host not allowed", status=403, error_type="Forbidden")
        if request.method in {"DELETE", "PUT"}:
            action = "Delete" if request.method == "DELETE" else "Editing"
            if self.remote:
                return _error(
                    f"{action} is disabled when inspect listens on all interfaces",
                    status=403,
                    error_type="Forbidden",
                )
            origin = request.headers.get("origin")
            if origin is not None and _hostname(origin) != host:
                return _error(
                    f"Cross-origin {action.lower()} refused",
                    status=403,
                    error_type="Forbidden",
                )
        try:
            response = await call_next(request)
        except _SelectionError as exc:
            return exc.response
        # UI assets use fixed (unhashed) file names.
        if not request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-cache")
        return response

    def _active_root(self, request: Request) -> Path:
        try:
            return resolve_results_selection(
                self.base_root,
                request.query_params.get("root"),
                allow_outside=not self.remote,
            )
        except ValueError as exc:
            raise _SelectionError(_error(str(exc))) from exc

    def _resolve(self, request: Request) -> tuple[str, Path, Path]:
        active = self._active_root(request)
        session_id = request.path_params["session_id"]
        try:
            session_dir = find_session_dir(session_id, results_root=active)
        except AmbiguousSessionError as exc:
            raise _SelectionError(
                _error(str(exc), status=409, error_type="Ambiguous")
            ) from exc
        if session_dir is None:
            raise _SelectionError(
                _error(
                    f"Session not found: {session_id}",
                    status=404,
                    error_type="NotFound",
                )
            )
        return session_id, session_dir, active

    def health(self, _request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "results_root": str(self.base_root),
                "roots": list_selectable_roots(self.base_root),
            }
        )

    def roots(self, request: Request) -> JSONResponse:
        selected = request.query_params.get("root") or "."
        active = self._active_root(request)
        body = ResultsRootsResponse(
            base_root=str(self.base_root),
            selected_root=selected,
            results_root=str(active),
            roots=[
                ResultsRootOption.model_validate(item)
                for item in list_selectable_roots(self.base_root)
            ],
        )
        return JSONResponse(body.model_dump())

    def browse(self, request: Request) -> JSONResponse:
        selected = request.query_params.get("path") or request.query_params.get("root")
        try:
            body = BrowseResponse(
                **list_browse_entries(
                    self.base_root, path=selected, allow_outside=not self.remote
                )
            )
        except ValueError as exc:
            return _error(str(exc), status=400)
        return JSONResponse(body.model_dump())

    def sessions(self, request: Request) -> JSONResponse:
        active = self._active_root(request)
        status = request.query_params.get("status", "all")
        if status not in {"running", "finished", "aborted", "error", "all"}:
            return _error("status must be running, finished, aborted, error, or all")
        has_score_raw = request.query_params.get("has_score")
        has_score: bool | None = None
        if has_score_raw in {"1", "true", "yes"}:
            has_score = True
        elif has_score_raw in {"0", "false", "no"}:
            has_score = False
        all_items = discover_sessions(results_root=active)
        facets = build_session_facets(all_items)
        trial_raw = request.query_params.get("trial_index")
        trial_index: int | None = None
        if trial_raw not in (None, ""):
            try:
                trial_index = int(trial_raw)
            except ValueError:
                return _error("trial_index must be an integer")
        items = filter_sessions(
            all_items,
            status=status,  # type: ignore[arg-type]
            scenario=request.query_params.get("scenario"),
            agent=request.query_params.get("agent"),
            model=request.query_params.get("model"),
            failure=request.query_params.get("problem"),
            failure_domain=request.query_params.get("failure_domain"),
            topo_size=request.query_params.get("topo_size"),
            trial_index=trial_index,
            q=request.query_params.get("q"),
            has_score=has_score,
            tag=request.query_params.get("tag"),
        )
        selected = request.query_params.get("root") or "."
        body = SessionListResponse(
            sessions=items,
            benchmarks=aggregate_benchmark_runs(items),
            facets=facets,
            results_root=str(active),
            selected_root=selected,
            total=len(items),
        )
        return JSONResponse(body.model_dump())

    def benchmark_progress(self, request: Request) -> JSONResponse:
        """Read-only live suite progress from ``runtime/benchmark_runs``."""
        status_raw = request.query_params.get("status", "running")
        status_filter = None if status_raw in {"", "all"} else status_raw
        under_raw = request.query_params.get("under")
        if under_raw:
            under = (self.base_root / under_raw).resolve()
            if self.remote and not under.is_relative_to(self.base_root):
                return _error(f"Results folder escapes root: {under_raw}")
        else:
            under = self._active_root(request)
        runs = list_benchmark_progress(status=status_filter, under=under)
        body = BenchmarkProgressResponse(runs=runs, total=len(runs))
        return JSONResponse(body.model_dump())

    async def llm_stats(self, request: Request) -> JSONResponse:
        """Completed LLM request stats for the posted session ids (one round trip)."""
        active = self._active_root(request)
        try:
            body = await request.json()
        except ValueError:
            return _error("Body must be JSON")
        keys = body.get("keys") if isinstance(body, dict) else None
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            return _error("keys must be a list of session ids")

        def collect() -> dict[str, Any]:
            sessions = find_session_dirs(keys, results_root=active, skip_ambiguous=True)
            return {key: llm_request_stats(path) for key, path in sessions.items()}

        # Cold caches parse every log in the folder; keep the loop responsive.
        stats = await run_in_threadpool(collect)
        return JSONResponse(LlmStatsResponse(stats=stats).model_dump())

    def session_detail(self, request: Request) -> JSONResponse:
        session_id, resolved, active = self._resolve(request)
        try:
            detail = detail_session_dir(resolved, results_root=active)
        except ValidationError:
            # The catalog also skips sessions with invalid metadata.
            detail = None
        if detail is None:
            return _error(
                f"Session not found: {session_id}", status=404, error_type="NotFound"
            )
        return JSONResponse(detail.model_dump())

    def session_delete(self, request: Request) -> JSONResponse:
        """Delete one session result directory under the active results root."""
        session_id, resolved, active = self._resolve(request)
        try:
            deleted = delete_session_result(resolved, results_root=active)
        except FileNotFoundError as exc:
            return _error(str(exc), status=404, error_type="NotFound")
        except ValueError as exc:
            return _error(str(exc), status=409, error_type="Conflict")
        return JSONResponse(
            {
                "deleted": True,
                "session_id": session_id,
                "session_dir": str(deleted),
            }
        )

    def session_timeline(
        self, request: Request, *, source: str | None = None
    ) -> JSONResponse:
        session_id, resolved, _ = self._resolve(request)
        source = source or request.query_params.get("source")
        if source is not None and source not in {"agent", "nika", "merged"}:
            return _error("source must be agent, nika, or merged")
        filter_source = None if source in {None, "merged"} else source
        events = build_session_timeline(resolved, source=filter_source)
        body = TimelineResponse(session_id=session_id, events=events, total=len(events))
        return JSONResponse(body.model_dump())

    def session_event(self, request: Request) -> JSONResponse:
        """One timeline event with its untruncated ``raw`` (``Show more``)."""
        event_id = request.path_params["event_id"]
        _, resolved, _ = self._resolve(request)
        loaders = {"agent": load_agent_events, "nika": load_nika_events}
        loader = loaders.get(event_id.split("-", 1)[0])
        if loader is not None:
            for event in loader(resolved, slim=False):
                if event.id == event_id:
                    return JSONResponse(event.model_dump())
        return _error(f"Event not found: {event_id}", status=404, error_type="NotFound")

    def session_scores(self, request: Request) -> JSONResponse:
        _, resolved, _ = self._resolve(request)
        return JSONResponse(load_scores(resolved).model_dump())

    def session_search(self, request: Request) -> JSONResponse:
        session_id, resolved, _ = self._resolve(request)
        query = request.query_params.get("q") or ""
        body = ContentSearchResponse(
            session_id=session_id,
            query=query,
            event_ids=session_content_hits(resolved, query),
        )
        return JSONResponse(body.model_dump())

    def session_annotations_get(self, request: Request) -> JSONResponse:
        _, resolved, _ = self._resolve(request)
        return JSONResponse(load_annotations(resolved).model_dump())

    async def session_annotations_put(self, request: Request) -> JSONResponse:
        _, resolved, _ = self._resolve(request)
        try:
            annotations = Annotations.model_validate(await request.json())
        except ValueError as exc:
            return _error(f"Invalid annotations: {exc}")
        try:
            saved = save_annotations(resolved, annotations)
        except ValueError as exc:
            return _error(str(exc), status=409, error_type="Conflict")
        return JSONResponse(saved.model_dump())

    def session_files(self, request: Request) -> JSONResponse:
        _, resolved, _ = self._resolve(request)
        files = list_raw_artifacts(resolved)
        return JSONResponse({"files": [f.model_dump() for f in files]})

    def session_raw(self, request: Request) -> Response:
        filename = request.path_params["filename"]
        _, resolved, _ = self._resolve(request)
        try:
            raw = read_raw_artifact(resolved, filename)
        except FileNotFoundError:
            return _error(
                f"Missing artifact: {filename}", status=404, error_type="NotFound"
            )
        return JSONResponse(raw.model_dump())

    def routes(self) -> list[Any]:
        routes: list[Any] = [
            Route("/api/health", self.health),
            Route("/api/roots", self.roots),
            Route("/api/browse", self.browse),
            Route("/api/sessions", self.sessions),
            Route("/api/benchmark-progress", self.benchmark_progress),
            Route("/api/llm-stats", self.llm_stats, methods=["POST"]),
            Route("/api/sessions/{session_id:path}/timeline", self.session_timeline),
            Route(
                "/api/sessions/{session_id:path}/events/{event_id}", self.session_event
            ),
            Route(
                "/api/sessions/{session_id:path}/messages",
                partial(self.session_timeline, source="agent"),
                name="session_messages",
            ),
            Route(
                "/api/sessions/{session_id:path}/nika",
                partial(self.session_timeline, source="nika"),
                name="session_nika",
            ),
            Route("/api/sessions/{session_id:path}/scores", self.session_scores),
            Route("/api/sessions/{session_id:path}/search", self.session_search),
            Route(
                "/api/sessions/{session_id:path}/annotations",
                self.session_annotations_get,
                methods=["GET"],
            ),
            Route(
                "/api/sessions/{session_id:path}/annotations",
                self.session_annotations_put,
                methods=["PUT"],
            ),
            Route("/api/sessions/{session_id:path}/files", self.session_files),
            Route("/api/sessions/{session_id:path}/raw/{filename}", self.session_raw),
            Route(
                "/api/sessions/{session_id:path}", self.session_detail, methods=["GET"]
            ),
            Route(
                "/api/sessions/{session_id:path}",
                self.session_delete,
                methods=["DELETE"],
            ),
        ]
        if _WWW_DIST.is_dir():
            assets_dir = _WWW_DIST / "assets"
            if assets_dir.is_dir():
                routes.append(
                    Mount("/assets", StaticFiles(directory=assets_dir), name="assets")
                )
            routes.append(Route("/", _spa_index))
            routes.append(Route("/{path:path}", _spa_index))
        return routes


def create_inspect_app(
    *, results_root: Path, bind_host: str | None = None
) -> Starlette:
    """Build the view API + static SPA.

    ``bind_host`` is the address ``serve_inspect`` listens on:

    - loopback: only loopback ``Host`` headers are served (blocks DNS rebinding);
    - all interfaces (``0.0.0.0`` / ``::``): read-only, limited to the base root;
    - ``None`` (embedding/tests): no host policy.

    Cross-origin writes (DELETE, PUT) are always refused.
    """
    handlers = _InspectHandlers(results_root=results_root, bind_host=bind_host)
    return Starlette(
        routes=handlers.routes(),
        middleware=[
            Middleware(BaseHTTPMiddleware, dispatch=handlers.guard),
            Middleware(GZipMiddleware, minimum_size=1024),
        ],
    )
