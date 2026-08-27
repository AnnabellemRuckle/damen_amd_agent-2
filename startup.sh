#!/usr/bin/env bash
# Azure App Service (Linux) startup command.
#
# Set this as the site's Startup Command:
#     bash /home/site/wwwroot/startup.sh
#
# --workers 1 is REQUIRED, not a tuning choice: extraction sessions and progress
# are held in memory, so a status poll that lands on a second worker process
# returns "session not found" and the UI reports a lost extraction.
set -e

PORT="${PORT:-8000}"

exec python -m uvicorn server:app \
  --host 0.0.0.0 \
  --port "${PORT}" \
  --workers 1 \
  --timeout-keep-alive 120 \
  --log-level warning
