"""Runtime configuration, overridable through environment variables."""

from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Root of the read-only build volume.  The layout is:
#   $BUILD_VOLUME/libraries/<library-name>/...
BUILD_VOLUME = Path(os.environ.get("BUILD_VOLUME", str(REPO_ROOT / "build-volume")))

# Writable directory that holds published artifacts, per-library state and the
# append-only metrics log.  Layout:
#   $ARTIFACTS_DIR/<library>.a                 last published regular archive
#   $ARTIFACTS_DIR/<library>.members.json      ordered member provenance
#   $ARTIFACTS_DIR/<library>.state.json        last success/failure state
#   $ARTIFACTS_DIR/metrics.jsonl               one JSON record per attempt
#   $ARTIFACTS_DIR/.tmp/                       in-progress temp archives
ARTIFACTS_DIR = Path(os.environ.get("ARTIFACTS_DIR", str(REPO_ROOT / "artifacts")))

LIBRARIES_DIRNAME = "libraries"
TMP_DIRNAME = ".tmp"
METRICS_FILENAME = "metrics.jsonl"

# The delivery budget: peak total bytes of *newly added files* produced by one
# conversion (temp part + published archive + metadata) must not exceed this.
PEAK_NEW_FILE_LIMIT = int(os.environ.get("PEAK_NEW_FILE_LIMIT", str(144 * 1024 * 1024)))

# The reference sample package contains 128 MiB of object payload.
REFERENCE_OBJECT_TOTAL = 128 * 1024 * 1024

CHUNK_SIZE = 1024 * 1024

NAME_RE = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
