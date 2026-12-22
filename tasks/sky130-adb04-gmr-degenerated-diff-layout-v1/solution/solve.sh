#!/bin/sh
set -eu
solution_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
mkdir -p /app/submission
cp "$solution_dir/layout.gds" /app/submission/layout.gds
chmod 0644 /app/submission/layout.gds
