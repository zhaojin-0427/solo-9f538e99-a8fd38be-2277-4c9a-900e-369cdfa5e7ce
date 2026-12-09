#!/usr/bin/env bash
# Generate (or regenerate) the sample build volume and seed last-good
# artifacts for the failure samples.  Only Python 3 + gcc/as/ar are required;
# the FastAPI service itself is installed via Docker or `pip install -r
# requirements.txt` (see README).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PY="${PYTHON:-python3}"
exec "$PY" scripts/make_samples.py
