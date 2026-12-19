"""HTTP health checks and the local, read-only download snapshot."""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterator
from typing import Literal

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, FiniteFloat, field_validator

from .progress import DownloadKind, DownloadProgress, ProgressStore

ALL_INTERFACES = (
    "0.0.0.0"  # nosec B104 - runs in a container; compose decides what's published
)
DEFAULT_PORT = 8080


class StatusRow(BaseModel):
    """Only fields needed by the terminal. Never include titles, URLs or logs."""

    kind: DownloadKind
    channel: str
    vod_id: str
    size_bytes: int
    duration: FiniteFloat
    speed: FiniteFloat
    percent: FiniteFloat | None
    eta: FiniteFloat | None
    status: Literal["", "reconnecting", "retrying", "joining"]

    @field_validator("channel", "vod_id")
    @classmethod
    def safe_label(cls, value: str) -> str:
        # Both config and extractor output can contain URLs or terminal escapes.
        return value if re.fullmatch(r"[\w.@ -]*", value) else "?"


def create_app(progress: ProgressStore | None = None) -> FastAPI:
    app = FastAPI(title="StreamDL", docs_url=None, redoc_url=None, openapi_url=None)

    # v3's Go handler answered any method; GET and HEAD cover health checkers.
    @app.api_route("/health", methods=["GET", "HEAD"], response_class=PlainTextResponse)
    async def health() -> str:
        return "OK"

    @app.get("/status", response_model=list[StatusRow])
    async def status(request: Request, response: Response) -> list[DownloadProgress]:
        # Check the socket peer and reject requests through proxies or other hosts.
        if (
            progress is None
            or request.client is None
            or request.client.host != "127.0.0.1"
            or request.headers.get("host", "").partition(":")[0] != "127.0.0.1"
            or "forwarded" in request.headers
            or "x-forwarded-for" in request.headers
        ):
            raise HTTPException(status_code=404)
        response.headers["Cache-Control"] = "no-store"
        return progress.snapshot()

    return app


class WebServer(uvicorn.Server):
    """uvicorn server that leaves signal handling to StreamDL's own shutdown logic.

    log_config=None stops uvicorn installing its own handlers and format; its
    loggers propagate to StreamDL's handlers instead.
    """

    def __init__(
        self, app: FastAPI, host: str = ALL_INTERFACES, port: int = DEFAULT_PORT
    ) -> None:
        super().__init__(
            uvicorn.Config(
                app,
                host=host,
                port=port,
                log_config=None,
                log_level="warning",
                access_log=False,
                proxy_headers=False,  # /status must see the actual socket peer
                lifespan="off",
            )
        )

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield
