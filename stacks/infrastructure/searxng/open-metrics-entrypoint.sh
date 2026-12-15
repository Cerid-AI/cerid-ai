#!/bin/sh
# Fill open_metrics on a private copy of settings.yml, then start SearXNG.
# SEARXNG_OPEN_METRICS empty or unset leaves /metrics off.
# This image reads SEARXNG_SETTINGS_PATH (one underscore). The image's
# own __SEARXNG_SETTINGS_PATH is a different variable and does not.
set -eu

runtime=/tmp/searxng-runtime
mkdir -p "$runtime"
cp /etc/searxng/settings.yml "$runtime/settings.yml"
chmod 644 "$runtime/settings.yml"

py=/usr/local/searxng/.venv/bin/python
if [ ! -x "$py" ]; then
  py=python3
fi
"$py" /etc/searxng/apply_open_metrics.py "$runtime/settings.yml"

export SEARXNG_SETTINGS_PATH="$runtime/settings.yml"
exec /usr/local/searxng/entrypoint.sh "$@"
