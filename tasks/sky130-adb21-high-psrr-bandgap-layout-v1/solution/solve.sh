#!/bin/sh
set -eu
mkdir -p /app/submission
cp "$(dirname "$0")/layout.gds" /app/submission/layout.gds
