#!/usr/bin/env bash
set -euo pipefail
mkdir -p /app/submission
cp "$(dirname "$0")/layout.gds" /app/submission/layout.gds
