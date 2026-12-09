#!/usr/bin/env bash
#
# Full local self-test for the GST thin->regular conversion deliverable.
#
#   scripts/selfcheck.sh
#
# It (re)generates the sample build volume + seeded last-good artifacts, runs
# the unit tests, starts the FastAPI app on 127.0.0.1:${PORT:-8000}, drives
# every endpoint with scripts/selfcheck.py (including the 128 MiB peak
# watchdog), byte-verifies the produced archives against the manifests and
# finally runs the GNU ld no-build-volume link verification.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PY="${PYTHON:-$ROOT/.venv/bin/python}"
if [[ ! -x "$PY" ]]; then
  PY="$(command -v python3)"
fi
echo "Using Python: $PY"

PORT="${PORT:-8000}"
BASE="http://127.0.0.1:${PORT}"
DL="$ROOT/.selfcheck-downloads"
LOG="/tmp/gst-uvicorn-${PORT}.log"

echo "==> [1/6] Generate sample build volume and seed last-good artifacts"
"$PY" scripts/make_samples.py

echo "==> [2/6] Run core unit tests"
"$PY" -m unittest discover -s tests -p 'test_*.py' -v

echo "==> [3/6] Start FastAPI/uvicorn on ${BASE}"
# Stop a stale server from a previous run if its pid file exists.
if [[ -f /tmp/gst-uvicorn-${PORT}.pid ]]; then
  old="$(cat /tmp/gst-uvicorn-${PORT}.pid || true)"
  if [[ -n "${old:-}" ]] && kill -0 "$old" 2>/dev/null; then kill "$old" || true; fi
  rm -f /tmp/gst-uvicorn-${PORT}.pid
fi
BUILD_VOLUME="$ROOT/build-volume" ARTIFACTS_DIR="$ROOT/artifacts" \
  "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" >"$LOG" 2>&1 &
SRV_PID=$!
echo "$SRV_PID" >"/tmp/gst-uvicorn-${PORT}.pid"
cleanup() {
  kill "$SRV_PID" 2>/dev/null || true
  wait "$SRV_PID" 2>/dev/null || true
}
trap cleanup EXIT

echo "==> [4/6] Run API end-to-end checks (health wait happens inside)"
rm -rf "$DL"; mkdir -p "$DL"
"$PY" scripts/selfcheck.py \
  --base-url "$BASE" \
  --artifacts "$ROOT/artifacts" \
  --download-dir "$DL" \
  --summary-out "$ROOT/docs/selfcheck-results.json"

echo "==> [5/6] Verify archive bytes/order with GNU ar-compatible reader"
"$PY" scripts/verify_output.py \
  "$DL/sample128.a" \
  "$ROOT/build-volume/libraries/sample128/ci/manifest.json" \
  "$ROOT/build-volume/libraries/sample128"
"$PY" scripts/verify_output.py \
  "$DL/dupnames.a" \
  "$ROOT/build-volume/libraries/dupnames/ci/manifest.json" \
  "$ROOT/build-volume/libraries/dupnames"

echo "==> [6/6] GNU ld link verification in a clean dir (no build volume)"
# Structural ar checks on the HTTP-downloaded artifacts.
echo "-- ar t sample128 (expect 16 members) --"
ar t "$DL/sample128.a" | tee "$DL/sample128.ar-t.txt"
test "$(grep -cE '^m[0-9]{2}\.o$' "$DL/sample128.ar-t.txt" || true)" -eq 16
echo "-- ar t dupnames (expect two foo.o) --"
ar t "$DL/dupnames.a" | tee "$DL/dupnames.ar-t.txt"
test "$(grep -c '^foo\.o$' "$DL/dupnames.ar-t.txt" || true)" -eq 2
for n in badmagic truncated ordermismatch missingobject swaplast; do
  ar t "$DL/${n}.lastgood.a" >/dev/null
  echo "  seeded last-good ${n}.lastgood.a is a valid ar archive"
done

bash "$ROOT/ldtest/run_ld_test.sh" "$DL/dupnames.a" "$DL/ld-work"

echo ""
echo "============================================================"
echo "SELF-CHECK COMPLETE: all API checks, byte verification and"
echo "GNU ld cases passed. Summary: docs/selfcheck-results.json"
echo "Server log: $LOG"
echo "Downloads:  $DL"
echo "============================================================"
