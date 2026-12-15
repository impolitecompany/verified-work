# Build from the repository root, because the service depends on ../client:
#
#     docker build -f service/Dockerfile -t vw-service .
#
# The image holds no database and no recorded model calls. See "Deploy" in service/README.md.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.8 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# Same layout as the repository: the service's lock file points at ../client.
WORKDIR /app/service
COPY client/pyproject.toml client/README.md /app/client/
COPY client/src /app/client/src
COPY service/pyproject.toml service/uv.lock service/README.md /app/service/
COPY service/src /app/service/src
RUN uv sync --frozen --no-dev

# Not root. /data is where the SQLite file goes when no database URL is given; on a platform with an
# ephemeral filesystem that file is lost on every deploy, so give the service a Postgres URL there.
RUN useradd --uid 10001 --no-create-home --home-dir /app --shell /usr/sbin/nologin app \
    && mkdir /data && chown app /data
USER app
ENV PATH="/app/service/.venv/bin:$PATH" \
    VW_DB_PATH=/data/vw_service.sqlite3

EXPOSE 8000
# The platform says which port to listen on through PORT; 8000 without it.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request as u; u.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/healthz', timeout=4)"
CMD ["sh", "-c", "exec uvicorn vw_service.app:app --host 0.0.0.0 --port \"${PORT:-8000}\""]
