FROM docker.io/library/python:3.13.16-slim-bookworm@sha256:a1165e272e578941b84abc79e4ab38a0305cd12803a5c4247979ac7655f4d641

LABEL org.opencontainers.image.source="https://github.com/CameronCandau/accession" \
      io.containers.autoupdate="registry"

ENV DEBIAN_FRONTEND=noninteractive \
    ACCESSION_CONFIG=/data/config \
    ACCESSION_DATA=/data \
    PATH=/app/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    XDG_CONFIG_HOME=/data/config

RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir uv==0.11.21 \
    && useradd --create-home --uid 1000 media

WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY accession ./accession
COPY beetsplug ./beetsplug
RUN uv sync --frozen --no-dev && chown -R media:media /app

USER media
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=6 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health/ready', timeout=5).read()"]
ENTRYPOINT ["python", "-m", "accession"]
CMD ["serve"]
