FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    GRID_RAG_HOST=0.0.0.0 \
    GRID_RAG_PORT=8000 \
    GRID_RAG_DB_PATH=/tmp/grid_rag_sentinel.db \
    GRID_RAG_CONFIG_PATH=/app/configs/grid_dispatch_rag.json

WORKDIR /app

COPY pyproject.toml requirements.txt ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"

CMD ["python3", "-m", "grid_rag_sentinel.server", "--host", "0.0.0.0", "--port", "8000"]
