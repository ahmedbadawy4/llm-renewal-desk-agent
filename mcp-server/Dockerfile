FROM python:3.15-slim

ENV PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Every dependency is pinned with hashes in requirements.txt, so pip installs nothing else.
COPY requirements.txt ./
RUN pip install --no-deps --require-hashes -r requirements.txt

COPY src ./src

RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin mcp
USER 10001

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8080/healthz', timeout=3)"]

CMD ["python", "-m", "renewal_mcp"]
