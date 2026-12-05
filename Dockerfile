# syntax=docker/dockerfile:1
# WITH_BROWSER=1 adds Playwright and Chromium, which hybrid mode needs (README, "Hybrid mode").
# The default image stays small; without the browser the service runs in public mode only.
FROM python:3.12-slim AS build
ARG WITH_BROWSER=0
WORKDIR /src
COPY pyproject.toml constraints.txt ./
COPY src ./src
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -c constraints.txt . \
    && if [ "$WITH_BROWSER" = "1" ]; then /opt/venv/bin/pip install --no-cache-dir -c constraints.txt ".[tools]"; fi

FROM python:3.12-slim
ARG WITH_BROWSER=0
ENV PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH" \
    TOR_FINDER_DB=/data/tor_finder.db \
    TOR_FINDER_HOST=0.0.0.0 \
    TOR_FINDER_PORT=8080
COPY --from=build /opt/venv /opt/venv
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin torfinder \
    && mkdir /data /credentials \
    && chown torfinder:torfinder /data /credentials \
    && chmod 700 /credentials
# Optional browser, installed as root (system packages) into a fixed path that the
# non-root user owns and can read at run time (PLAYWRIGHT_BROWSERS_PATH above).
RUN if [ "$WITH_BROWSER" = "1" ]; then \
        mkdir -p "$PLAYWRIGHT_BROWSERS_PATH" \
        # Playwright's bundled Node needs libatomic, which the slim image lacks.
        && apt-get update \
        && apt-get install -y --no-install-recommends libatomic1 \
        && playwright install --with-deps chromium \
        && chown -R torfinder:torfinder "$PLAYWRIGHT_BROWSERS_PATH" \
        && rm -rf /var/lib/apt/lists/*; \
    fi
USER torfinder
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import os,urllib.request as u; u.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('TOR_FINDER_PORT', '8080'), timeout=4)"]
CMD ["python", "-m", "tor_finder.main"]
