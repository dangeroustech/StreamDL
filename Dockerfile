FROM mwader/static-ffmpeg:9.1-1 AS ffmpeg

# JS runtime for yt-dlp's YouTube challenge solving (yt-dlp-ejs)
FROM denoland/deno:bin-2.9.10 AS deno

# Builds the venv; uv stays out of the final image
FROM python:3.14-slim-trixie AS build

WORKDIR /app
ENV UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN pip install --no-cache-dir uv==0.13.5

# Dependencies first, so code changes don't reinstall them
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project --no-editable --no-cache

COPY streamdl ./streamdl
RUN uv sync --frozen --no-dev --no-editable --no-cache

# A release must install the version advertised by its Docker tag.
ARG RELEASE_TAG
RUN if [ -n "$RELEASE_TAG" ]; then \
      installed=$(.venv/bin/python -c 'from importlib.metadata import version; print(version("streamdl"))') && \
      echo "Checking StreamDL $installed against $RELEASE_TAG" && test "v$installed" = "$RELEASE_TAG"; \
    fi

FROM python:3.14-slim-trixie

# util-linux provides setpriv for switching to PUID/PGID.
# tini reaps orphaned post-script children, and tzdata supplies recording time zones.
RUN apt-get update && \
    apt-get install -y --no-install-recommends util-linux tini tzdata ca-certificates && \
    rm -rf /var/lib/apt/lists/*

COPY --from=deno /deno /usr/local/bin/deno
COPY --from=ffmpeg /ffmpeg /ffprobe /usr/local/bin/

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    STREAMDL_DEFAULT_CONFIG=/app/config/config.yml

COPY --from=build /app/.venv /app/.venv

COPY justfile /app/justfile
COPY entrypoint.sh /app/entrypoint.sh
COPY --chmod=755 status.sh /usr/local/bin/status
RUN chmod +x /app/entrypoint.sh && \
    ln -s /app/.venv/bin/streamdl /usr/local/bin/streamdl

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
  CMD ["/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8080/health', timeout=5)"]

ENTRYPOINT ["/usr/bin/tini", "--", "/app/entrypoint.sh"]
