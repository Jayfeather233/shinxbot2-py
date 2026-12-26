# syntax=docker/dockerfile:1.7
FROM python:3.12-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai

WORKDIR /app

RUN groupadd --gid 10001 shinxbot \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin shinxbot

# Install only the runtime package; no compiler/ImageMagick needed.
COPY pyproject.toml README_PYTHON.md ./
COPY src ./src
# Override with --build-arg PIP_INDEX_URL=https:// mirrors in restricted networks.
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir -i "${PIP_INDEX_URL}" . \
    && rm -rf /root/.cache

# Default resources are copied into the image so named volumes get seeded too.
COPY resource ./resource
RUN mkdir -p /app/config /app/data /app/log /app/backup /app/plugins \
    && chown -R shinxbot:shinxbot /app

USER shinxbot

EXPOSE 8080
VOLUME ["/app/config", "/app/data", "/app/resource", "/app/log", "/app/backup", "/app/plugins"]

ENTRYPOINT ["shinxbot"]
CMD ["run"]
