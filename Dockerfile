# ---------------------------------------------------------------------------
# LEDGERCORE application image
#
# Multi-stage build: wheels are produced in a throwaway builder stage so the
# runtime image carries no compilers, no test tooling and no build cache.
# ---------------------------------------------------------------------------
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build

# Build argument so a core-only image stays possible: the intelligence layer is
# optional, and its wheels (scikit-learn, shap, numpy) dominate the image size.
# Default is WITH the AI layer, because the reference deployment enables it.
ARG LEDGERCORE_EXTRAS="ml"

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential libpq-dev \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src ./src

# ``--wheel-dir`` without ``--no-deps`` is required: the runtime stage installs
# with ``--no-index``, so every transitive dependency must be present in /wheels.
# The previous version used ``--no-deps``, which left the runtime image unable to
# satisfy its own requirements and made ``docker compose up`` fail at build time.
RUN python -m pip install --upgrade pip \
    && python -m pip wheel --wheel-dir /wheels ".[${LEDGERCORE_EXTRAS}]"

# ---------------------------------------------------------------------------
FROM python:3.12-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    LEDGERCORE_ENVIRONMENT=production \
    LEDGERCORE_LOG_JSON=true

# libpq is required by psycopg at runtime; curl is used by the healthcheck.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libpq5 curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 1001 ledgercore \
    && useradd --system --uid 1001 --gid ledgercore --create-home ledgercore

WORKDIR /app

# The extra must be repeated here. ``pip install ledgercore`` installs only the
# base requirements, so even though the builder placed the numpy/scikit-learn/
# shap wheels in /wheels they were never selected, and the AI worker failed at
# runtime with "No module named 'numpy'". ARG values are not inherited by later
# stages, so the build argument is re-declared.
ARG LEDGERCORE_EXTRAS="ml"

COPY --from=builder /wheels /wheels
RUN python -m pip install --no-index --find-links=/wheels "ledgercore[${LEDGERCORE_EXTRAS}]" \
    && rm -rf /wheels

# Artifact directories must exist and be writable before dropping privileges;
# the AI layer writes model artefacts and datasets here.
RUN mkdir -p /app/var/ai/models /app/var/ai/datasets /app/var/ai/mlruns

COPY alembic.ini ./alembic.ini
COPY migrations ./migrations
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh

RUN chmod +x /usr/local/bin/entrypoint.sh \
    && mkdir -p /app/var \
    && chown -R ledgercore:ledgercore /app

USER ledgercore

EXPOSE 8000

# Liveness only: readiness (which touches the database) is checked by the
# orchestrator against /ready so a slow database does not restart the pod.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["api"]
