#!/usr/bin/env bash
# Bounded, loopback-only workload. See docs/operations/isolated-validation.md.
set -euo pipefail
exec python3 "$(dirname "$0")/scripts/load_test.py" "$@"
