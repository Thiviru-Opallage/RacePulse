"""Versioned, read-only replay and engineering API."""

import logging
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from racepulse.config import Settings
from racepulse.domain import Session, Snapshot
from racepulse.service import AlertSettings, Engineering, Service
from racepulse.storage import Postgres

log = logging.getLogger(__name__)


class EngineeringQuery(AlertSettings):
    t: float = Field(ge=0)


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        service = Service(settings or Settings())
        try:
            if isinstance(service.archive, Postgres):
                service.archive.initialize()
            app.state.racepulse = service
            yield
        finally:
            service.close()

    app = FastAPI(
        title="RacePulse",
        version="0.1.0",
        lifespan=lifespan,
        description="Historical race replay. Times are seconds from the session's UTC origin.",
    )

    def service(request: Request):
        return request.app.state.racepulse

    Store = Annotated[Service, Depends(service)]

    @app.exception_handler(KeyError)
    async def not_found(request: Request, exc: KeyError):
        return JSONResponse({"detail": "Session or driver was not found"}, status_code=404)

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception):
        log.error("RacePulse request failed at %s", request.url.path, exc_info=exc)
        return JSONResponse(
            {"detail": "Replay service is temporarily unavailable"}, status_code=503
        )

    @app.get("/healthz", tags=["System"], summary="Liveness check")
    def health():
        return {"status": "ok", "mode": "historical"}

    @app.get("/readyz", tags=["System"], summary="Check archive readiness")
    def ready(store: Store):
        if isinstance(store.archive, Postgres):
            with store.archive.pool.connection() as conn:
                conn.execute("SELECT 1 FROM racepulse_session LIMIT 1")
        return {"status": "ready"}

    @app.get("/v1/sessions", response_model=list[Session], tags=["Replay"])
    def sessions(store: Store):
        return store.catalog()

    @app.get("/v1/sessions/{session_id}", response_model=Session, tags=["Replay"])
    def session(session_id: str, store: Store):
        return store.session(session_id)

    @app.get("/v1/sessions/{session_id}/snapshot", response_model=Snapshot, tags=["Replay"])
    def snapshot(
        session_id: str,
        t: Annotated[float, Query(ge=0, allow_inf_nan=False)],
        store: Store,
    ):
        if t > store.session(session_id).duration:
            raise HTTPException(422, "Replay time is outside the session")
        return store.snapshot(session_id, t)

    @app.get(
        "/v1/sessions/{session_id}/drivers/{driver}/engineering",
        response_model=Engineering,
        tags=["Engineering"],
    )
    def engineering(
        session_id: str,
        driver: Annotated[str, Path(pattern=r"^[A-Z0-9]{2,4}$")],
        query: Annotated[EngineeringQuery, Query()],
        store: Store,
    ):
        if query.t > store.session(session_id).duration:
            raise HTTPException(422, "Replay time is outside the session")
        return store.engineering(session_id, query.t, driver, query)

    return app


app = create_app()
