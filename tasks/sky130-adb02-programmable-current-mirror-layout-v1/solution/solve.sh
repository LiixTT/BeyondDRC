#!/bin/sh
set -eu
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
mkdir -p /app/submission
cp "$SCRIPT_DIR/layout.gds" /app/submission/layout.gds
