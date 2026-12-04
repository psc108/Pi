from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from pimon import __version__
from pimon.agent.collectors import Sampler

_bearer = HTTPBearer(auto_error=False)


def create_app(sampler: Sampler, token: str, manage_sampler: bool = True) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if manage_sampler:
            sampler.start()
        yield
        if manage_sampler:
            sampler.stop()

    def require_token(
        creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    ) -> None:
        if creds is None or not secrets.compare_digest(
            creds.credentials.encode(), token.encode()
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid or missing bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )

    app = FastAPI(
        title="pimon agent",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/api/v1/info", dependencies=[Depends(require_token)])
    def info() -> dict[str, Any]:
        return {"agent_version": __version__, **sampler.info}

    @app.get("/api/v1/metrics", dependencies=[Depends(require_token)])
    def metrics() -> dict[str, Any]:
        return sampler.snapshot()

    return app
