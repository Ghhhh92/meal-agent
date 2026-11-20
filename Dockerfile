FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOST=0.0.0.0 \
    PORT=8000 \
    MOCK_FIRST_TOKEN_MS=0 \
    MOCK_CHUNK_MS=0 \
    MEAL_AGENT_SESSION_DB=/tmp/meal-agent/sessions.db

RUN python -m pip install --no-cache-dir 'pydantic~=2.9'

COPY api api
COPY dialog dialog
COPY gen gen
COPY retrieval retrieval
COPY solver solver
COPY verify verify
COPY data/lexicons data/lexicons
COPY data/processed/recipe_cards.json data/processed/recipe_cards.json
COPY data/raw/profiles_50.json data/raw/profiles_50.json

USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s \
    CMD ["python", "-c", "import json, os, urllib.request; health = json.load(urllib.request.urlopen('http://127.0.0.1:' + os.environ['PORT'] + '/healthz', timeout=2)); raise SystemExit(not health['ready'])"]

CMD ["python", "-m", "api.mock_server"]
