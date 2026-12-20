"""HTTP health checks, local download status and manual channel checks."""

from __future__ import annotations

import asyncio
import contextlib
import math
import re
from collections.abc import Iterator
from dataclasses import replace
from typing import Literal

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, FiniteFloat, field_validator

from .progress import Activity, DownloadKind, DownloadProgress, ProgressStore

ALL_INTERFACES = (
    "0.0.0.0"  # nosec B104 - runs in a container; compose decides what's published
)
DEFAULT_PORT = 8080


def _safe_label(value: str) -> str:
    # Both config and extractor output can contain URLs or terminal escapes.
    return value if re.fullmatch(r"[\w.@ -]*", value) else "?"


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

    safe_label = field_validator("channel", "vod_id")(_safe_label)


class StatusSnapshot(BaseModel):
    downloads: list[StatusRow]
    activity: Activity | None = None
    next_check_seconds: int | None = None
    recheck_pending: bool = False

    @field_validator("activity")
    @classmethod
    def safe_activity(cls, value: Activity | None) -> Activity | None:
        if value is None:
            return None
        return replace(
            value, channel=_safe_label(value.channel), vod_id=_safe_label(value.vod_id)
        )


def _require_local(request: Request) -> None:
    # Check the socket peer and reject requests through proxies or other hosts.
    if (
        request.client is None
        or request.client.host != "127.0.0.1"
        or not re.fullmatch(
            r"127\.0\.0\.1(?::[0-9]+)?", request.headers.get("host", "")
        )
        or "forwarded" in request.headers
        or "x-forwarded-for" in request.headers
    ):
        raise HTTPException(status_code=404)


def create_app(
    progress: ProgressStore | None = None, *, recheck: asyncio.Event | None = None
) -> FastAPI:
    app = FastAPI(title="StreamDL", docs_url=None, redoc_url=None, openapi_url=None)

    # v3's Go handler answered any method; GET and HEAD cover health checkers.
    @app.api_route("/health", methods=["GET", "HEAD"], response_class=PlainTextResponse)
    async def health() -> str:
        return "OK"

    @app.get("/status", response_model=list[StatusRow] | StatusSnapshot)
    async def status(
        request: Request, response: Response, activity: bool = False
    ) -> list[DownloadProgress] | StatusSnapshot:
        _require_local(request)
        if progress is None:
            raise HTTPException(status_code=404)
        response.headers["Cache-Control"] = "no-store"
        downloads = progress.snapshot()
        if not activity:
            return downloads  # Preserve the original array for existing clients.
        deadline = progress.next_check_at
        return StatusSnapshot(
            downloads=[
                StatusRow.model_validate(row, from_attributes=True) for row in downloads
            ],
            activity=progress.activity,
            recheck_pending=recheck is not None and recheck.is_set(),
            next_check_seconds=(
                None
                if deadline is None
                else max(0, math.ceil(deadline - asyncio.get_running_loop().time()))
            ),
        )

    @app.post("/recheck", status_code=202)
    async def request_recheck(request: Request) -> Response:
        _require_local(request)
        # A web page must not be able to trigger a check with a form POST.
        if (
            recheck is None
            or "origin" in request.headers
            or request.headers.get("x-streamdl-action") != "recheck"
        ):
            raise HTTPException(status_code=404)
        recheck.set()
        return Response(status_code=202)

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
