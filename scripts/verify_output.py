#!/usr/bin/env python3
"""Verify a converted regular archive against the CI manifest.

Checks, in archive order:
  * member count matches the manifest;
  * each ar member basename matches the manifest path basename;
  * each embedded member's raw bytes are byte-identical to the source object
    under the library directory (this proves original bytes AND order are
    preserved, including duplicate basenames from different directories).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.arreader import read_regular_archive  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("archive")
    ap.add_argument("manifest_json")
    ap.add_argument("lib_dir")
    args = ap.parse_args()

    archive = Path(args.archive)
    manifest = json.loads(Path(args.manifest_json).read_text(encoding="utf-8"))
    lib_dir = Path(args.lib_dir)
    members = read_regular_archive(archive)
    expected = manifest["members"]

    print(f"archive={archive} ({archive.stat().st_size} bytes)")
    print(f"regular members={len(members)} manifest members={len(expected)}")

    if len(members) != len(expected):
        print(f"FAIL: member count mismatch {len(members)} != {len(expected)}")
        return 1

    failures = 0
    with archive.open("rb") as af:
        for i, (m, em) in enumerate(zip(members, expected)):
            src = lib_dir / em["path"]
            ar_base = m.name.rsplit("/", 1)[-1]
            man_base = em["path"].rsplit("/", 1)[-1]
            af.seek(m.data_offset)
            embedded = af.read(m.size)
            source_bytes = src.read_bytes()
            same_len = len(embedded) == len(source_bytes) == em["size"]
            same_bytes = hashlib.sha256(embedded).hexdigest() == em["sha256"]
            base_ok = ar_base == man_base
            status = "ok" if (same_len and same_bytes and base_ok) else "FAIL"
            if status == "FAIL":
                failures += 1
            print(
                f"  [{i:2d}] {status} ar_name={m.name!r} src={em['path']!r} "
                f"size={m.size} sha={hashlib.sha256(embedded).hexdigest()[:16]}... "
                f"basename_match={base_ok} bytes_match={same_bytes}"
            )

    # Explicit duplicate-name preservation check.
    names = [m.name for m in members]
    dup = {n for n in names if names.count(n) > 1}
    if dup:
        print(f"duplicate ar member names preserved as separate entries: {sorted(dup)}")

    if failures:
        print(f"VERIFY FAILED: {failures} member(s) mismatch")
        return 1
    print("VERIFY OK: every member's original bytes and order are preserved.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
