"""Per-library state and append-only conversion metrics persistence."""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from .config import METRICS_FILENAME


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def state_path_for(artifacts_root: Path, name: str) -> Path:
    return artifacts_root / f"{name}.state.json"


def members_path_for(artifacts_root: Path, name: str) -> Path:
    return artifacts_root / f"{name}.members.json"


def artifact_path_for(artifacts_root: Path, name: str) -> Path:
    return artifacts_root / f"{name}.a"


def load_state(artifacts_root: Path, name: str) -> dict[str, Any]:
    path = state_path_for(artifacts_root, name)
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def atomic_write_json(path: Path, payload: dict[str, Any], tracker=None) -> None:
    """Write JSON via a temp file + atomic replace (same directory)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        data = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n").encode("utf-8")
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if tracker is not None:
            tracker.set_size(tmp_path, len(data))
        os.replace(tmp_path, path)
        if tracker is not None:
            tracker.rename(tmp_path, path)
        _fsync_dir(path.parent)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def append_metrics(artifacts_root: Path, record: dict[str, Any]) -> Path:
    artifacts_root.mkdir(parents=True, exist_ok=True)
    path = artifacts_root / METRICS_FILENAME
    record = {"ts": _now_iso(), **record}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    return path


def read_metrics(artifacts_root: Path, limit: int = 100) -> list[dict[str, Any]]:
    path = artifacts_root / METRICS_FILENAME
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    out: list[dict[str, Any]] = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def previous_artifact_info(artifacts_root: Path, name: str) -> dict[str, Any] | None:
    art = artifact_path_for(artifacts_root, name)
    if not art.is_file():
        return None
    state = load_state(artifacts_root, name)
    last_success = state.get("last_success") or {}
    return {
        "available": True,
        "download_url": f"/api/libraries/{name}/artifact",
        "size": art.stat().st_size,
        "sha256": last_success.get("archive_sha256"),
        "published_at": last_success.get("published_at"),
        "member_count": last_success.get("member_count"),
    }
