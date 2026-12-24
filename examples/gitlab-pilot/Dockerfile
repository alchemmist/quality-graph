# Browser execution image for examples/gitlab-pilot (LAB-04).
#
# The `browser` profile of qg.yaml runs its job in
# `registry.example.com/ci/python-docker:1.0`, which had no reproducible
# definition: job 6 of the real project 2 pilot failed because that image was
# missing from the registry. This Dockerfile is the recorded recipe. Build and
# tag it once, then push it to the registry the profile names, so every rerun
# executes the same bytes:
#
#     docker build -t registry.example.com/ci/python-docker:1.0 .
#     docker push  registry.example.com/ci/python-docker:1.0
#
# To use another registry, retag the build and point the
# `profiles.browser.container` of qg.yaml at the new reference; nothing else in
# the example changes.
#
# Contents: pinned Python 3.12, Docker CLI + Compose plugin (the pinned daemon
# is the `docker:27.5.1-dind` service), and pinned Playwright with Chromium and
# its system dependencies baked in, so browser.sh performs no runtime download.

FROM python:3.12-slim

# Docker CLI of the same 27.5.1 series as the pinned DinD service, so the
# client never negotiates against an unknown daemon, plus the Compose plugin
# as a static binary. Both versions are ARG-pinned for reproducible builds.
ARG DOCKER_CLI_VERSION=27.5.1
ARG DOCKER_COMPOSE_VERSION=v2.35.0
# Playwright must match the version browser.py and the tests were written for.
# Chromium and its system packages are installed at build time with
# --with-deps, not at job time.
ARG PLAYWRIGHT_VERSION=1.51.0

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl; \
    rm -rf /var/lib/apt/lists/*; \
    curl -fsSL -o docker.tgz \
        "https://download.docker.com/linux/static/stable/x86_64/docker-${DOCKER_CLI_VERSION}.tgz"; \
    tar -xzf docker.tgz -C /usr/local/bin --strip-components=1 \
        "docker/docker"; \
    rm docker.tgz; \
    mkdir -p /usr/local/lib/docker/cli-plugins; \
    curl -fsSL -o /usr/local/lib/docker/cli-plugins/docker-compose \
        "https://github.com/docker/compose/releases/download/${DOCKER_COMPOSE_VERSION}/docker-compose-linux-x86_64"; \
    chmod +x /usr/local/lib/docker/cli-plugins/docker-compose; \
    docker --version; \
    docker compose version

RUN set -eux; \
    python -m pip install "playwright==${PLAYWRIGHT_VERSION}"; \
    python -m playwright install --with-deps chromium; \
    rm -rf /var/lib/apt/lists/*
