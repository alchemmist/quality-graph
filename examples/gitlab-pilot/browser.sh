#!/bin/sh
set -eu
for attempt in $(seq 1 30); do
    if docker info >/dev/null 2>&1; then break; fi
    sleep 2
done
docker info >/dev/null
docker compose -p "qg-${CI_JOB_ID}" up -d --wait
python -m pip install playwright==1.51.0
python -m playwright install --with-deps chromium
python browser.py
