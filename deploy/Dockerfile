FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MALLOC_ARENA_MAX=2 \
    TZ=UTC \
    QUANT_BOT_ROOT=/app

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 quant \
    && useradd --uid 1000 --gid 1000 --create-home --shell /bin/bash quant

COPY pyproject.toml README.md ./
COPY core ./core
COPY integrations ./integrations
COPY config ./config

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir . \
    && mkdir -p /app/state /app/logs /app/data /app/reports \
    && chown -R 1000:1000 /app

USER 1000:1000

CMD ["quant-bot", "run"]
