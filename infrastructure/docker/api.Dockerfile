# syntax=docker/dockerfile:1

FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# System deps needed by common ML/runtime libs (kept minimal for the API image;
# the training image is separate and heavier — see training/ for GPU workflows).
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential curl git ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY apps/__init__.py ./apps/__init__.py
COPY apps/api ./apps/api
COPY packages ./packages

RUN pip install --upgrade pip \
    && pip install -e .

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD curl -f http://localhost:8000/health || exit 1

CMD ["uvicorn", "apps.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
