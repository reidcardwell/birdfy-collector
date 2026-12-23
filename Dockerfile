# syntax=docker/dockerfile:1
ARG TARGETARCH=amd64
FROM ghcr.io/astral-sh/uv:0.11.26 AS uv

FROM python:3.12-slim AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN uv sync --locked --no-dev --no-install-project --no-cache --no-build && uv sync --locked --no-dev --no-editable --no-cache

FROM python:3.12-slim AS runtime
ARG BUILD_VERSION=0.3.0
LABEL io.hass.version=$BUILD_VERSION \
      io.hass.type=app
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    BIRDFY_COLLECTOR_DATA_DIR=/data
VOLUME /data
EXPOSE 8099
# Only opens a TCP connection, so no page route is exempt from access checks.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-c", "import socket; socket.create_connection(('127.0.0.1', 8099), 3).close()"]
CMD ["birdfy-collector", "serve"]

# Home Assistant calls arm64 "aarch64", so the arch label is set per platform.
FROM runtime AS arch-amd64
LABEL io.hass.arch=amd64
FROM runtime AS arch-arm64
LABEL io.hass.arch=aarch64
FROM arch-${TARGETARCH}
