"""纯OpenAPI导出不读取凭据、不导入BrowserGym。"""

import argparse
import base64
import json
import sqlite3
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from web_agent_governance.contracts import (
    CatalogView,
    EpisodeView,
    ErrorView,
    EventPage,
    HealthView,
    Integrity,
    JobCreate,
    JobPage,
    JobStatus,
    JobView,
    KnowledgeVersion,
    PublicEvent,
    StepPage,
    StepView,
)
from web_agent_governance.evidence.export import controlled_path, read_back, sha256_bytes
from web_agent_governance.evidence.flow import (
    FlowCreate,
    FlowId,
    FlowPage,
    FlowStepRequest,
    FlowStepView,
    FlowStrategy,
    FlowView,
    append_flow_step,
    create_flow,
    flow_page,
    flow_steps,
    get_flow,
)
from web_agent_governance.evidence.governance import (
    candidate_page,
    create_candidate,
    decide,
    decision_page,
    get_candidate,
    get_version,
    read_active,
    register_version,
    version_page,
)
from web_agent_governance.evidence.governance_contracts import (
    ActiveSelection,
    CandidateCreate,
    CandidateId,
    CandidatePage,
    CandidateView,
    DecisionCreate,
    DecisionPage,
    DecisionView,
    OkuId,
    VersionPage,
    VersionView,
)
from web_agent_governance.evidence.pair_index import PairPage, PairView, get_pair, pair_page
from web_agent_governance.evidence.policy import (
    PolicyCandidateCreate,
    PolicyCandidateWait,
    PolicyId,
    PolicyPage,
    PolicyRequest,
    PolicyView,
    create_policy_candidate,
    evaluate_policy,
    get_policy,
    policy_page,
)
from web_agent_governance.evidence.research import (
    CandidateValidationCreate,
    CandidateValidationView,
    ComparisonCreate,
    ComparisonId,
    ComparisonPage,
    ComparisonView,
    UsageExport,
    ValidationId,
    comparison_page,
    create_comparison,
    get_comparison,
    get_validation,
    usage_export,
    validate_candidate,
)
from web_agent_governance.evidence.store import DEFAULT_ROOT, Store, StoreError, catalog


def create_app(data_root: Path = DEFAULT_ROOT, api_port: int = 8000) -> FastAPI:
    initialized_store: Store | None = None
    initialization_lock = threading.Lock()

    def store() -> Store:
        nonlocal initialized_store
        # OpenAPI不触碰生产DB；无lifespan的测试client首次合法请求也只迁移一次。
        with initialization_lock:
            if initialized_store is None:
                initialized_store = Store(data_root)
            return initialized_store

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        store()
        yield

    app = FastAPI(
        lifespan=lifespan,
        title="WKG Local Console",
        version="1.0.0",
        responses={403: {"model": ErrorView}, 415: {"model": ErrorView}, 422: {"model": ErrorView}},
    )

    @app.middleware("http")
    async def local_boundary(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        try:
            host = urlsplit("//" + request.headers.get("host", ""))
            host_allowed = (
                host.hostname in {"localhost", "127.0.0.1", "::1"}
                and host.port == api_port
                and host.username is None
            )
        except ValueError:
            host_allowed = False
        origin = request.headers.get("origin")
        allowed_origins = {
            f"http://{hostname}:{port}"
            for hostname in ("localhost", "127.0.0.1", "[::1]")
            for port in (api_port, 5173)
        }
        if not host_allowed or (origin is not None and origin not in allowed_origins):
            return JSONResponse(
                status_code=403,
                content=ErrorView(
                    code="local_only", message="Local Host and Origin required"
                ).model_dump(),
            )
        if (
            request.method == "POST"
            and request.headers.get("content-type", "").split(";")[0] != "application/json"
        ):
            return JSONResponse(
                status_code=415,
                content=ErrorView(
                    code="json_required", message="JSON request required"
                ).model_dump(),
            )
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, error: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=ErrorView(
                code="invalid_request", message="Request does not match the public schema"
            ).model_dump(),
        )

    @app.exception_handler(StoreError)
    async def store_error(request: Request, error: StoreError) -> JSONResponse:
        return JSONResponse(
            status_code=error.status,
            content=ErrorView(code=error.code, message=str(error)).model_dump(),
        )

    errors: dict[int | str, dict[str, Any]] = {
        400: {"model": ErrorView},
        404: {"model": ErrorView},
        409: {"model": ErrorView},
        503: {"model": ErrorView},
    }

    @app.get("/api/v1/health", response_model=HealthView)
    def health() -> HealthView:
        return HealthView(worker=store().health())

    @app.get("/api/v1/catalog", response_model=CatalogView)
    def presets() -> CatalogView:
        return catalog()

    @app.post("/api/v1/jobs", response_model=JobView, status_code=202, responses=errors)
    def submit(request: JobCreate) -> JobView:
        return store().submit(request)

    @app.get("/api/v1/jobs", response_model=JobPage, responses=errors)
    def jobs(
        limit: int = Query(20, ge=1, le=50),
        cursor: str | None = None,
        source: Literal["new", "imported"] | None = None,
        status: JobStatus | None = None,
    ) -> JobPage:
        return store().page(limit, cursor, source, status)

    @app.get("/api/v1/jobs/{run_id}", response_model=JobView, responses=errors)
    def job(run_id: str) -> JobView:
        return store().get(run_id)

    @app.get("/api/v1/pairs", response_model=PairPage, responses=errors)
    def pairs(
        limit: int = Query(20, ge=1, le=50),
        cursor: str | None = Query(None, pattern=r"^pair_[0-9a-f]{64}$"),
        run_id: str | None = Query(None, min_length=1, max_length=128),
    ) -> PairPage:
        return pair_page(store(), limit, cursor, run_id)

    @app.get("/api/v1/pairs/{pair_id}", response_model=PairView, responses=errors)
    def pair(pair_id: str) -> PairView:
        return get_pair(store(), pair_id)

    @app.post(
        "/api/v1/research/comparisons",
        response_model=ComparisonView,
        status_code=201,
        responses=errors,
    )
    def compare_research_runs(request: ComparisonCreate) -> ComparisonView:
        return create_comparison(store(), request)

    @app.get("/api/v1/research/comparisons", response_model=ComparisonPage, responses=errors)
    def research_comparisons(
        limit: int = Query(20, ge=1, le=50),
        cursor: int = Query(0, ge=0),
    ) -> ComparisonPage:
        return comparison_page(store(), limit, cursor)

    @app.get(
        "/api/v1/research/comparisons/{comparison_id}",
        response_model=ComparisonView,
        responses=errors,
    )
    def research_comparison(comparison_id: ComparisonId) -> ComparisonView:
        return get_comparison(store(), comparison_id)

    @app.post(
        "/api/v1/research/validations",
        response_model=CandidateValidationView,
        status_code=201,
        responses=errors,
    )
    def research_validate_candidate(request: CandidateValidationCreate) -> CandidateValidationView:
        return validate_candidate(store(), request)

    @app.get(
        "/api/v1/research/validations/{validation_id}",
        response_model=CandidateValidationView,
        responses=errors,
    )
    def research_validation(validation_id: ValidationId) -> CandidateValidationView:
        return get_validation(store(), validation_id)

    @app.get("/api/v1/research/usage", response_model=UsageExport, responses=errors)
    def research_usage() -> UsageExport:
        return usage_export(store())

    @app.post(
        "/api/v1/research/policy",
        response_model=PolicyView,
        status_code=201,
        responses=errors,
    )
    def decide_policy(request: PolicyRequest) -> PolicyView:
        return evaluate_policy(store(), request)

    @app.get("/api/v1/research/policy", response_model=PolicyPage, responses=errors)
    def policy_records(
        limit: int = Query(20, ge=1, le=50),
        cursor: int = Query(0, ge=0),
    ) -> PolicyPage:
        return policy_page(store(), limit, cursor)

    @app.get("/api/v1/research/policy/{policy_id}", response_model=PolicyView, responses=errors)
    def policy_record(policy_id: PolicyId) -> PolicyView:
        return get_policy(store(), policy_id)[0]

    @app.post(
        "/api/v1/research/policy/{policy_id}/candidates",
        response_model=CandidateView,
        status_code=201,
        responses=errors,
    )
    def save_policy_candidate(
        policy_id: PolicyId, request: PolicyCandidateCreate
    ) -> CandidateView | JSONResponse:
        # B-5：治理流窗口未到时 create_policy_candidate 正常返回 WATCH 等待结论，
        # 用 202 + 结构化等待对象响应，不再把「还没做」当 409 硬失败。
        result = create_policy_candidate(store(), policy_id, request)
        if isinstance(result, PolicyCandidateWait):
            return JSONResponse(status_code=202, content=result.model_dump())
        return result

    @app.post(
        "/api/v1/research/flows",
        response_model=FlowView,
        status_code=201,
        responses=errors,
    )
    def create_research_flow(request: FlowCreate) -> FlowView:
        return create_flow(store(), request)

    @app.get("/api/v1/research/flows/{flow_id}/next", responses=errors)
    def experiment_next(flow_id: FlowId) -> dict[str, object]:
        from web_agent_governance.evidence.experiment import next_work

        return next_work(store(), flow_id)

    @app.get("/api/v1/research/experiments/{experiment_id}/report", responses=errors)
    def experiment_report(experiment_id: str) -> dict[str, Any]:
        from web_agent_governance.evidence.experiment_report import build_report

        return build_report(store(), experiment_id)

    @app.get("/api/v1/research/flows", response_model=FlowPage, responses=errors)
    def research_flows(
        limit: int = Query(20, ge=1, le=50),
        cursor: FlowId | None = None,
    ) -> FlowPage:
        return flow_page(store(), limit, cursor)

    @app.get("/api/v1/research/flows/{flow_id}", response_model=FlowView, responses=errors)
    def research_flow(flow_id: FlowId) -> FlowView:
        return get_flow(store(), flow_id)

    @app.get(
        "/api/v1/research/flows/{flow_id}/steps",
        response_model=list[FlowStepView],
        responses=errors,
    )
    def research_flow_steps(
        flow_id: FlowId, strategy: FlowStrategy | None = None
    ) -> list[FlowStepView]:
        return flow_steps(store(), flow_id, strategy)

    @app.post(
        "/api/v1/research/flows/{flow_id}/steps",
        response_model=FlowStepView,
        status_code=201,
        responses=errors,
    )
    def append_research_flow_step(flow_id: FlowId, request: FlowStepRequest) -> FlowStepView:
        return append_flow_step(store(), flow_id, request)

    @app.post("/api/v1/knowledge/versions", response_model=VersionView, responses=errors)
    def save_version(request: KnowledgeVersion) -> VersionView:
        return register_version(store(), request)

    @app.get("/api/v1/knowledge/{oku_id}/versions", response_model=VersionPage, responses=errors)
    def versions(
        oku_id: OkuId,
        limit: int = Query(20, ge=1, le=50),
        cursor: int = Query(0, ge=0),
    ) -> VersionPage:
        return version_page(store(), oku_id, limit, cursor)

    @app.get(
        "/api/v1/knowledge/{oku_id}/versions/{version}",
        response_model=VersionView,
        responses=errors,
    )
    def version(oku_id: OkuId, version: int) -> VersionView:
        return get_version(store(), oku_id, version)

    @app.post("/api/v1/candidates", response_model=CandidateView, responses=errors)
    def save_candidate(request: CandidateCreate) -> CandidateView:
        return create_candidate(store(), request)

    @app.get("/api/v1/candidates", response_model=CandidatePage, responses=errors)
    def candidates(
        oku_id: OkuId | None = None,
        limit: int = Query(20, ge=1, le=50),
        cursor: CandidateId | None = None,
    ) -> CandidatePage:
        return candidate_page(store(), oku_id, limit, cursor)

    @app.get("/api/v1/candidates/{candidate_id}", response_model=CandidateView, responses=errors)
    def candidate(candidate_id: CandidateId) -> CandidateView:
        return get_candidate(store(), candidate_id)

    @app.get("/api/v1/knowledge/{oku_id}/active", response_model=ActiveSelection, responses=errors)
    def active(oku_id: OkuId) -> ActiveSelection:
        return read_active(store(), oku_id)

    @app.post("/api/v1/knowledge/{oku_id}/decisions", response_model=DecisionView, responses=errors)
    def save_decision(oku_id: OkuId, request: DecisionCreate) -> DecisionView:
        return decide(store(), oku_id, request)

    @app.get("/api/v1/knowledge/{oku_id}/decisions", response_model=DecisionPage, responses=errors)
    def decisions(
        oku_id: OkuId,
        limit: int = Query(20, ge=1, le=50),
        cursor: int = Query(0, ge=0),
    ) -> DecisionPage:
        return decision_page(store(), oku_id, limit, cursor)

    @app.post(
        "/api/v1/jobs/{run_id}/cancel", response_model=JobView, status_code=202, responses=errors
    )
    def cancel(run_id: str) -> JobView:
        return store().cancel(run_id)

    def unpublished(row: Any) -> EpisodeView:
        if row["integrity"] == "integrity_error":
            return EpisodeView(
                state="integrity_error",
                integrity=Integrity(
                    status="integrity_error",
                    reasons=[row["result_reason"] or "integrity_error"],
                ),
            )
        if row["phase"] == "terminal":
            reason = (
                "cancelled_before_start"
                if (
                    row["status"] == "cancelled"
                    and row["started_at"] is None
                    and row["owner"] is None
                    and row["cancel_requested_at"] is not None
                )
                else "no_trusted_publication"
            )
            return EpisodeView(
                state="terminal_without_episode",
                integrity=Integrity(status="unverified"),
                terminal_reason=reason,
            )
        return EpisodeView(state="pending", integrity=Integrity(status="unverified"), retry_after=2)

    def evidence(run_id: str, row: sqlite3.Row | None = None) -> tuple[Path, EpisodeView]:
        row = store().row(run_id) if row is None else row
        root = Path(row["run_dir"])
        if not (root / "episode.json").exists():
            if row["publication_sha"] or (data_root / "published" / f"{run_id}.json").exists():
                return root, EpisodeView(
                    state="integrity_error",
                    integrity=Integrity(status="integrity_error", reasons=["episode_missing"]),
                )
            return root, unpublished(row)
        try:
            episode = read_back(root)
        except ValueError:
            try:
                legacy = json.loads((root / "episode.json").read_bytes())
            except ValueError:
                return root, EpisodeView(
                    state="integrity_error",
                    integrity=Integrity(status="integrity_error", reasons=["episode_invalid"]),
                )
            if (
                not isinstance(legacy, dict)
                or "schema_version" in legacy
                or row["source"] != "imported"
                or row["publication_sha"]
            ):
                return root, EpisodeView(
                    state="integrity_error",
                    integrity=Integrity(status="integrity_error", reasons=["episode_invalid"]),
                )
            return root, EpisodeView(
                state="legacy",
                integrity=Integrity(status="unverified"),
                legacy_status=legacy.get("status"),
            )
        if row["publication_sha"] or (data_root / "published" / f"{run_id}.json").exists():
            from web_agent_governance.evidence.publication import verify

            try:
                marker = verify(store(), run_id, episode=episode, row=row)
                episode = episode.model_copy(update={"integrity": marker.integrity})
            except (StoreError, ValueError, OSError):
                episode = episode.model_copy(
                    update={
                        "integrity": Integrity(
                            status="integrity_error", reasons=["publication_invalid"]
                        )
                    }
                )
        state: Literal["published", "integrity_error"] = (
            "integrity_error" if episode.integrity.status == "integrity_error" else "published"
        )
        if episode.integrity.status == "integrity_error":
            return root, EpisodeView(
                state="integrity_error", episode=episode, integrity=episode.integrity
            )
        if row["source"] == "new" and not row["publication_sha"]:
            return root, unpublished(row)
        return root, EpisodeView(state=state, episode=episode, integrity=episode.integrity)

    @app.get("/api/v1/runs/{run_id}/episode", response_model=EpisodeView, responses=errors)
    def episode(run_id: str) -> EpisodeView | JSONResponse:
        _, view = evidence(run_id)
        if view.state == "pending":
            return JSONResponse(status_code=202, content=view.model_dump())
        return view

    def lines(
        run_id: str, stream: str, cursor: str | None
    ) -> tuple[list[tuple[int, dict[str, object]]], str | None, bool, Integrity]:
        row = store().row(run_id)
        root, view = evidence(run_id, row)
        path = root / f"{stream}.jsonl"
        if stream == "steps" and row["source"] == "imported" and not path.exists():
            cache = data_root / "view-cache" / run_id
            if (cache / "metadata.json").exists():
                metadata = json.loads((cache / "metadata.json").read_bytes())
                cached = cache / "steps.jsonl"
                if metadata.get("source_episode_sha256") != sha256_bytes(
                    (root / "episode.json").read_bytes()
                ) or metadata.get("steps_sha256") != sha256_bytes(cached.read_bytes()):
                    raise StoreError("integrity_error", "Historical JSON view cache changed", 409)
                path = cached
        identity = f"{run_id}:{row['attempt_id']}:{stream}"
        offset = 0
        if cursor:
            try:
                value = json.loads(base64.urlsafe_b64decode(cursor))
                if value["identity"] != identity:
                    raise ValueError
                offset = int(value["offset"])
            except (ValueError, KeyError, TypeError):
                raise StoreError("reset_required", "Cursor identity changed", 409) from None
        size = path.stat().st_size if path.exists() else 0
        file_identity = None
        if path.exists():
            stat = path.stat()
            file_identity = f"{stat.st_dev}:{stat.st_ino}:{stat.st_ctime_ns if size == 0 else ''}"
        if cursor and (value.get("file_identity") != file_identity or offset > size):
            raise StoreError("reset_required", "Stream file changed", 409)
        if offset < 0:
            raise StoreError("reset_required", "Invalid stream offset", 409)
        items = []
        partial = False
        consumed = offset
        prefix_hash = sha256_bytes(b"")
        if path.exists():
            with path.open("rb") as handle:
                # 前缀摘要绑定已消费内容；哈希流式读取，不把整文件载入内存。
                import hashlib

                digest = hashlib.sha256()
                remaining = offset
                while remaining:
                    chunk = handle.read(min(65536, remaining))
                    if not chunk:
                        raise StoreError(
                            "reset_required", "Stream truncated during cursor check", 409
                        )
                    digest.update(chunk)
                    remaining -= len(chunk)
                if cursor and value.get("prefix_sha") != digest.hexdigest():
                    raise StoreError("reset_required", "Consumed stream changed", 409)
                page_bytes = 0
                for _ in range(50):
                    raw = handle.readline(262145)
                    if not raw:
                        break
                    if len(raw) > 262144:
                        raise StoreError(
                            "event_too_large", "Stream line exceeds public page budget", 409
                        )
                    if page_bytes + len(raw) > 262144:
                        break
                    if not raw.endswith(b"\n"):
                        partial = True
                        break
                    try:
                        data = json.loads(raw)
                        if not isinstance(data, dict):
                            raise ValueError
                    except ValueError:
                        partial = True
                        break
                    items.append((consumed, data))
                    consumed += len(raw)
                    page_bytes += len(raw)
                    digest.update(raw)
                prefix_hash = digest.hexdigest()
        token = None
        if consumed < size and items and not partial:
            token = base64.urlsafe_b64encode(
                json.dumps(
                    dict(
                        identity=identity,
                        offset=consumed,
                        file_identity=file_identity,
                        prefix_sha=prefix_hash,
                    )
                ).encode()
            ).decode()
        integrity = view.integrity if view.state != "pending" else Integrity(status="unverified")
        return items, token, partial or view.state == "pending", integrity

    @app.get("/api/v1/runs/{run_id}/events", response_model=EventPage, responses=errors)
    def events(run_id: str, cursor: str | None = None) -> EventPage:
        items, next_cursor, partial, integrity = lines(run_id, "events", cursor)
        return EventPage(
            items=[PublicEvent(offset=o, data=d) for o, d in items],
            next_cursor=next_cursor,
            partial=partial,
            integrity=integrity,
        )

    @app.get("/api/v1/runs/{run_id}/steps", response_model=StepPage, responses=errors)
    def steps(run_id: str, cursor: str | None = None) -> StepPage:
        items, next_cursor, partial, integrity = lines(run_id, "steps", cursor)
        return StepPage(
            items=[StepView.model_validate(d) for _, d in items],
            next_cursor=next_cursor,
            partial=partial,
            integrity=integrity,
        )

    @app.get("/api/v1/runs/{run_id}/artifacts/{artifact_id}", responses=errors)
    def artifact(run_id: str, artifact_id: str) -> FileResponse:
        root, view = evidence(run_id)
        if not view.episode or view.integrity.status != "valid":
            raise StoreError("not_published", "Verified artifact list is unavailable", 409)
        for ref in view.episode.artifact_manifest:
            allowed = (
                ref.path in {"resolved_config.json", "knowledge-snapshot.json"}
                or (ref.path.startswith("requests/") and ref.path.endswith(".json"))
                or ref.path.endswith(".png")
            )
            if allowed and sha256_bytes(ref.path.encode())[:24] == artifact_id:
                path = controlled_path(root, ref.path)
                if sha256_bytes(path.read_bytes()) != ref.sha256:
                    raise StoreError("integrity_error", "Artifact hash mismatch", 409)
                return FileResponse(
                    path,
                    media_type="image/png" if ref.path.endswith(".png") else "application/json",
                )
        raise StoreError("not_found", "Unknown public artifact", 404)

    static_root = Path.cwd() / "web" / "dist"
    if static_root.is_dir():
        app.mount("/", StaticFiles(directory=static_root, html=True), name="console")
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(create_app().openapi(), indent=2) + "\n")


if __name__ == "__main__":
    main()
