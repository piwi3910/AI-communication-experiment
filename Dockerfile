# The ace app image: API, dashboard, CLI and migrations. Built for linux/arm64 on the
# kw cluster's BuildKit (deploy/kw/build.sh).
FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY alembic.ini ./
COPY examples ./examples
RUN uv sync --frozen --no-dev
# The pinned CPython-for-WASI runtime that agent codecs run in, verified by hash.
RUN ACE_RUNTIME_DIR=/app/runtime .venv/bin/ace runtime fetch

FROM python:3.13-slim
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin ace
WORKDIR /app
COPY --from=build /app /app
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 ACE_RUNTIME_DIR=/app/runtime
USER 10001
EXPOSE 8000
CMD ["uvicorn", "ace.web:app", "--host", "0.0.0.0", "--port", "8000"]
