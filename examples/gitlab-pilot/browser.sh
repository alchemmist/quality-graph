#!/bin/sh
# Browser end-to-end step of examples/gitlab-pilot.
# Playwright and Chromium are baked into the job image by the sibling Dockerfile
# (registry.example.com/ci/python-docker:1.0), so this script performs no
# network download at execution time. It starts Compose, verifies the pinned
# browser toolchain is actually present, then runs the check.
set -eu
for attempt in $(seq 1 30); do
    if docker info >/dev/null 2>&1; then break; fi
    sleep 2
done
docker info >/dev/null
docker compose -p "qg-${CI_JOB_ID}" up -d --wait
python - <<'PY'
# Offline toolchain check: imports and the pinned Chromium executable must exist
# because the image installed them at build time. Any miss is an image build
# defect, not something to patch up with a runtime download.
from importlib.metadata import version
from pathlib import Path

import playwright  # noqa: F401  proves the package is baked into the job image
from playwright.sync_api import sync_playwright

with sync_playwright() as runtime:
    executable = Path(runtime.chromium.executable_path)
    assert executable.is_file(), f"missing chromium executable: {executable}"
print(f"playwright {version('playwright')} with pinned chromium ready")
PY
python browser.py
