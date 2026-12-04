FROM python:3.14-alpine
WORKDIR /app
# Cache dependencies separately from application code.
COPY backend/pyproject.toml backend/uv.lock backend/.python-version ./
RUN --mount=from=ghcr.io/astral-sh/uv:0.12.0,source=/uv,target=/bin/uv \
    uv sync --locked --no-dev --no-install-project
COPY backend/src ./src
RUN --mount=from=ghcr.io/astral-sh/uv:0.12.0,source=/uv,target=/bin/uv \
    uv sync --locked --no-dev
COPY frontend ./frontend
COPY LICENSE docs/THIRD_PARTY_NOTICES.md ./
RUN adduser -D app && mkdir /data && chown app /data
# The commit the image was built from, shown by /health and the viewer.
ARG VERSION=dev
ENV PATH="/app/.venv/bin:$PATH" OPEN_MEMORY_FRONTEND_DIR=/app/frontend OPEN_MEMORY_DB=/data/open-memory.db PORT=8080 \
    OPEN_MEMORY_VERSION=$VERSION
USER app
CMD ["open-memory-server"]
