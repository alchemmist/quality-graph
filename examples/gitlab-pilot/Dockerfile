# Use the same architecture as the runner, including arm64 on Apple Silicon.
ARG DOCKER_CLI_VERSION=27.5.1
FROM docker:${DOCKER_CLI_VERSION}-cli AS tools
FROM python:3.12-slim-bookworm
ARG PLAYWRIGHT_VERSION=1.51.0
COPY --from=tools /usr/local/bin/docker /usr/local/bin/docker
COPY --from=tools /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
RUN docker --version && docker compose version && \
    python -m pip install "playwright==${PLAYWRIGHT_VERSION}" && \
    python -m playwright install --with-deps chromium && \
    rm -rf /var/lib/apt/lists/*
