FROM python:3.13.15-slim

WORKDIR /app
COPY pyproject.toml ./
COPY src/ ./src/
COPY config/models.json ./config/models.json
RUN python -m pip install --no-cache-dir ".[mcp,scheduler,cloud-data,diagnosis]"
COPY data/seed/ ./data/seed/
RUN python -c "from pathlib import Path; from mcp_servers.common.store import SqliteStore; SqliteStore.from_csv(Path('data/seed'), Path('data/cache/field.db')).close()"
RUN useradd --create-home --uid 10001 cfa && mkdir -p /app/state && chown cfa:cfa /app/state

ENV MCP_SERVER=work_orders \
    PYTHONPATH=/app/src \
    HOST=0.0.0.0 \
    PORT=8080 \
    MCP_REQUIRE_KEY=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_BACKEND=sqlite \
    WRITE_MODE=queue \
    LOCAL_DATA_DIR=/app/data/cache \
    OUTBOX_DIR=/app/state
USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["python", "-m", "mcp_servers"]
