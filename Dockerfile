# AI Speaking Reviewer image: one image, two commands (API and worker). Non-root, runtime dependencies only.
# Base image pinned by digest (same pin as the Control Plane image).
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app/src
RUN groupadd --system app && useradd --system --gid app --home-dir /app app \
    && mkdir -p /data/audio && chown app:app /data/audio
WORKDIR /app
COPY requirements/prod.txt requirements/prod.txt
RUN pip install --require-hashes -r requirements/prod.txt
COPY alembic.ini ./
COPY alembic alembic
COPY src src
# What a server needs beside the image: it takes these files from here, so it never needs the repository (DEPLOY_1JAN.md).
COPY deploy deploy
RUN python -m compileall -q src >/dev/null
USER app
ENV AISR_AUDIO_DIR=/data/audio
EXPOSE 8000
# API by default; the worker service overrides the command.
CMD ["uvicorn", "speaking_reviewer.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
