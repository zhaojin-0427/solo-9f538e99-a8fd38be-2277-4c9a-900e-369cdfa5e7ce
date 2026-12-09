#!/usr/bin/env bash
#
# No-build-volume GNU ld verification for a converted regular archive.
#
# Usage:
#   scripts/ld_link_test.sh /path/to/dupnames.a [workdir]
#
# The archive is copied into a fresh empty directory together with the
# freestanding test objects; the build volume is never referenced.  Three
# explicit GNU ld links are performed:
#   t_a  -> a_only() selects the FIRST  same-named foo.o (dirA), exit code 1
#   t_b  -> b_only() selects the SECOND same-named foo.o (dirB), exit code 2
#   who  -> competing who() resolves to the FIRST/preferred member, exit 100
#
# Exits 0 only if every expectation holds.
set -u

ARCHIVE="${1:?usage: $0 /path/to/dupnames.a [workdir]}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="${LDTEST_SRC:-$SCRIPT_DIR/src}"

if [[ ! -f "$ARCHIVE" ]]; then
  echo "ERROR: archive not found: $ARCHIVE" >&2
  exit 2
fi

WORK="${2:-$(mktemp -d /tmp/gst-ld-XXXXXX)}"
mkdir -p "$WORK"
# Fresh, empty-ish verification directory: only the downloaded artifact and
# the test objects live here.
cp "$ARCHIVE" "$WORK/conv.a"

echo "============================================================"
echo "GNU ld link verification"
echo "archive      : $ARCHIVE"
echo "copied to    : $WORK/conv.a"
echo "sources      : $SRC_DIR"
echo "ld version   : $(ld --version | head -1)"
echo "gcc version  : $(gcc --version | head -1)"
echo "work dir     : $WORK"
echo "============================================================"

# Prove the regular archive is self-contained: no build-volume absolute paths
# may be embedded in member headers or object strings.
if strings "$WORK/conv.a" | grep -qE 'build-volume|/workspace/build-volume|libraries/dupnames/objects/dir'; then
  echo "FAIL: archive contains references to the build volume paths:" >&2
  strings "$WORK/conv.a" | grep -E 'build-volume|libraries/dupnames/objects/dir' | head >&2
  exit 3
else
  echo "[ok] archive contains no build-volume path strings"
fi

# Compile the freestanding test programs (no libc / crt objects).
gcc -ffreestanding -nostdlib -O0 -Wall -Wextra -c "$SRC_DIR/exit.s"  -o "$WORK/exit.o"
gcc -ffreestanding -nostdlib -O0 -Wall -Wextra -c "$SRC_DIR/t_a.c"   -o "$WORK/t_a.o"
gcc -ffreestanding -nostdlib -O0 -Wall -Wextra -c "$SRC_DIR/t_b.c"   -o "$WORK/t_b.o"
gcc -ffreestanding -nostdlib -O0 -Wall -Wextra -c "$SRC_DIR/t_who.c" -o "$WORK/t_who.o"

REPORT="$WORK/ld-test-report.txt"
: > "$REPORT"
FAIL=0

run_case() {
  local name="$1" expect="$2" testobj="$3"
  echo "" | tee -a "$REPORT"
  echo "---- case $name: expect exit code $expect ----" | tee -a "$REPORT"
  ( cd "$WORK" && ld -Map "$name.map" -o "prog_$name" "$testobj" exit.o conv.a 2> "$name.ld.err" )
  local ld_rc=$?
  cat "$WORK/$name.ld.err" | tee -a "$REPORT"
  if [[ $ld_rc -ne 0 ]]; then
    echo "FAIL [$name]: ld exited $ld_rc" | tee -a "$REPORT"
    FAIL=1
    return
  fi
  ( cd "$WORK" && "./prog_$name" ); local run_rc=$?
  echo "run $name -> exit code $run_rc (expected $expect)" | tee -a "$REPORT"
  if [[ "$run_rc" -ne "$expect" ]]; then
    echo "FAIL [$name]: expected $expect, got $run_rc" | tee -a "$REPORT"
    FAIL=1
  else
    echo "PASS [$name]" | tee -a "$REPORT"
  fi
  echo "-- map archive selection --" | tee -a "$REPORT"
  grep -nE 'conv\.a\(|^\s*[0-9]+:.*conv\.a' "$WORK/$name.map" | head -12 | tee -a "$REPORT" || true
  echo "-- symbols in linked binary --" | tee -a "$REPORT"
  nm "$WORK/prog_$name" | grep -E ' (T|W) ' | tee -a "$REPORT" || true
}

run_case t_a   1   t_a.o
run_case t_b   2   t_b.o
run_case t_who 100 t_who.o

echo "" | tee -a "$REPORT"
echo "Report written: $REPORT"
echo "Artifacts in $WORK:"
ls -l "$WORK" | sed 's/^/  /'

if [[ $FAIL -eq 0 ]]; then
  echo ""
  echo "ALL LD CASES PASSED: two same-named foo.o members each linkable;"
  echo "competing 'who' resolves to the first/preferred member (exit 100)."
  exit 0
fi
echo "LD VERIFICATION FAILED" >&2
exit 1
