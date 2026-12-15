#!/usr/bin/env bash
# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2
#
# Write the committed caddy adapt fixture from the running gateway container.
# cerid-gateway's caddy reads the Caddyfile on stdin. This host session runs
# it; the fixture is adapt output, not a hand-written JSON document.
#
# Usage, from the repo root:
#   scripts/gateway-adapt-fixture.sh [path/to/Caddyfile]
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
caddyfile=${1:-"$root/stacks/gateway/Caddyfile"}
out_dir="$root/scripts/tests/fixtures"
out="$out_dir/gateway-caddy.adapt.json"
sha="$out_dir/gateway-caddy.adapt.sha256"

mkdir -p "$out_dir"
docker exec -i cerid-gateway caddy adapt --adapter caddyfile --config /dev/stdin < "$caddyfile" > "$out"
if command -v shasum >/dev/null 2>&1; then
  shasum -a 256 "$caddyfile" | awk '{print $1}' > "$sha"
else
  sha256sum "$caddyfile" | awk '{print $1}' > "$sha"
fi
printf 'wrote %s\n' "$out"
