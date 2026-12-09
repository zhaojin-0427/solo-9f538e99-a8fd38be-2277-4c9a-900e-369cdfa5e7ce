"""Core conversion orchestration: validate, index, stream-build, publish.

Memory/disk design
------------------
* Object bytes are never copied into a staging directory.  Each object is
  streamed once through a metered reader into the growing temp archive while
  its SHA-256 is updated.  The ELF symbol index uses a few small seek/read
  metadata reads (also metered).
* The temp archive lives in ``$ARTIFACTS_DIR/.tmp`` and is atomically renamed
  to ``$ARTIFACTS_DIR/<name>.a`` on success: temp file and published product
  are the same inode, so the 128 MiB payload is counted once against the
  144 MiB peak-new-file budget.
* Every failure -- including early validation (bad magic, truncation, manifest
  mismatch, missing object) -- is recorded in the per-library state and the
  metrics log.  On failure the temp part is removed and the previous published
  ``<name>.a`` (if any) is left untouched and remains downloadable.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from . import config
from .arwriter import ArchiveWriter, OutputMember, ar_basename
from .elf import read_elf_info
from .errors import (
    DIGEST_MISMATCH,
    INTERNAL_ERROR,
    MANIFEST_MISMATCH,
    OBJECT_MISSING,
    ConversionError,
    LibraryNotFound,
)
from .manifest import cross_check, find_manifest, find_thin_archive, load_manifest
from .meter import MeteredReader, PeakByteTracker, ReadMeter, TrackedWriter
from .state import (
    append_metrics,
    atomic_write_json,
    artifact_path_for,
    load_state,
    members_path_for,
    state_path_for,
    _fsync_dir,
)
from .thin import parse_thin_archive

_NAME_RE = re.compile(config.NAME_RE)


def validate_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ConversionError(
            "INVALID_LIBRARY_NAME",
            f"库名 {name!r} 非法：只允许字母、数字、点、下划线、连字符，且以字母或数字开头。",
            status=400,
        )
    return name


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(config.CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _record_failure(
    *,
    artifacts_root: Path,
    name: str,
    prior_state: dict[str, Any],
    err: ConversionError,
    meter: ReadMeter,
    tracker: PeakByteTracker,
    duration: float,
    attempt_id: str,
) -> None:
    """Persist failure state/metrics without destroying the last success."""
    try:
        state = dict(prior_state or {})
        state["name"] = name
        state["schema"] = "gst-library-state/v1"
        # The existing last_success (seeded or from an earlier release) is
        # preserved by the shallow copy; never overwrite it with failure data.
        failure = {
            "at": _now(),
            "ok": False,
            "code": err.code,
            "message": err.message,
            "details": err.details,
            "duration_seconds": round(duration, 4),
            "object_bytes_read": meter.total_bytes,
            "peak_new_file_bytes": tracker.peak_bytes,
        }
        state["last_failure"] = failure
        history = state.get("history")
        if not isinstance(history, list):
            history = []
        history.append(
            {
                "at": failure["at"], "ok": False, "code": err.code,
                "object_bytes_read": meter.total_bytes,
                "peak_new_file_bytes": tracker.peak_bytes,
                "duration_seconds": failure["duration_seconds"],
            }
        )
        state["history"] = history[-20:]
        atomic_write_json(state_path_for(artifacts_root, name), state, tracker)
        append_metrics(
            artifacts_root,
            {
                "name": name, "attempt_id": attempt_id, "ok": False, "code": err.code,
                "message": err.message,
                "object_bytes_read": meter.total_bytes,
                "object_bytes_logical": meter.report()["object_bytes_logical"],
                "read_calls": meter.total_calls,
                "peak_new_file_bytes": tracker.peak_bytes,
                "peak_limit_bytes": config.PEAK_NEW_FILE_LIMIT,
                "duration_seconds": round(duration, 4),
            },
        )
    except Exception as exc:  # noqa: BLE001 - bookkeeping must not mask the real error
        import sys

        print(f"[converter] failed to persist failure state for {name}: {exc}", file=sys.stderr)


def convert_library(*, lib_dir: Path, artifacts_root: Path, name: str) -> dict[str, Any]:
    """Run one conversion.  Raises :class:`ConversionError` on any check failure."""
    name = validate_name(name)
    lib_dir = Path(lib_dir)
    artifacts_root = Path(artifacts_root)
    attempt_id = uuid.uuid4().hex[:12]
    started = time.perf_counter()

    if not lib_dir.is_dir():
        raise LibraryNotFound(name, str(lib_dir))

    artifacts_root.mkdir(parents=True, exist_ok=True)
    tmp_dir = artifacts_root / config.TMP_DIRNAME
    tmp_dir.mkdir(parents=True, exist_ok=True)

    prior_state = load_state(artifacts_root, name)
    meter = ReadMeter()
    tracker = PeakByteTracker()
    part_path: Path | None = None

    try:
        thin_path = find_thin_archive(lib_dir, name)
        manifest_path = find_manifest(lib_dir)

        try:
            thin_bytes = thin_path.read_bytes()
        except OSError as exc:
            raise ConversionError(
                "ARCHIVE_UNREADABLE", f"薄归档无法读取 {thin_path}：{exc}", status=500
            ) from exc

        thin = parse_thin_archive(thin_bytes, source=str(thin_path))
        manifest = load_manifest(manifest_path)
        pairs = cross_check(thin.members, manifest, lib_dir, thin_base=thin_path.parent)

        # ---- ELF index pass: magic / ET_REL checks + symbol names ----------
        planned: list[OutputMember] = []
        member_results: list[dict[str, Any]] = []
        for i, (tm, mm, obj_path) in enumerate(pairs):
            try:
                st = obj_path.stat()
            except FileNotFoundError as exc:
                raise ConversionError(
                    OBJECT_MISSING,
                    f"成员对象缺失：清单第 {i + 1} 项 {mm.path!r} 解析为 {obj_path}，但文件不存在。",
                    details={"path": mm.path, "resolved": str(obj_path), "position": i},
                ) from exc
            except OSError as exc:
                raise ConversionError(
                    OBJECT_MISSING, f"成员对象无法访问 {mm.path!r}：{exc}",
                    details={"path": mm.path},
                ) from exc
            if not os.path.isfile(obj_path):
                raise ConversionError(
                    OBJECT_MISSING, f"成员路径不是普通文件：{mm.path!r} -> {obj_path}",
                    details={"path": mm.path},
                )

            meter.set_logical_size(mm.path, st.st_size)
            if mm.size is not None and mm.size != st.st_size:
                raise ConversionError(
                    MANIFEST_MISMATCH,
                    f"成员 {mm.path!r} 实际尺寸 {st.st_size} 与清单 size {mm.size} 不符。",
                    details={"path": mm.path, "actual_size": st.st_size, "manifest_size": mm.size},
                )
            if tm.declared_size and tm.declared_size != st.st_size:
                raise ConversionError(
                    MANIFEST_MISMATCH,
                    f"成员 {mm.path!r} 实际尺寸 {st.st_size} 与薄归档头记录的 "
                    f"{tm.declared_size} 不符（对象可能在归档后被换版）。",
                    details={"path": mm.path, "actual_size": st.st_size,
                             "archive_size": tm.declared_size},
                )

            with MeteredReader(obj_path, meter, mm.path, "elf-index") as reader:
                elf_info = read_elf_info(reader)

            planned.append(
                OutputMember(
                    index=i,
                    source_path=mm.path,
                    ar_name=ar_basename(mm.path),
                    size=st.st_size,
                    mode=st.st_mode & 0o777,
                    symbols=list(elf_info.symbols),
                )
            )

        # ---- Streaming build + digest verification -------------------------
        part_path = tmp_dir / f"{name}.{attempt_id}.part"
        final_path = artifact_path_for(artifacts_root, name)
        members_meta_path = members_path_for(artifacts_root, name)
        state_path = state_path_for(artifacts_root, name)

        with part_path.open("wb") as raw:
            writer = ArchiveWriter(TrackedWriter(raw, tracker, part_path))
            writer.prepare(planned)
            writer.write_prefix(planned)

            for i, (tm, mm, obj_path) in enumerate(pairs):
                pm = planned[i]
                # Header must immediately precede this member's payload so the
                # precomputed armap offsets match the real byte layout.
                writer.write_member_header(pm)
                digest = hashlib.sha256()
                with MeteredReader(obj_path, meter, mm.path, "body-stream") as reader:
                    while True:
                        chunk = reader.read(config.CHUNK_SIZE)
                        if not chunk:
                            break
                        digest.update(chunk)
                        writer.write_payload_chunk(chunk)

                actual_sha = digest.hexdigest()
                if actual_sha != mm.sha256:
                    raise ConversionError(
                        DIGEST_MISMATCH,
                        f"成员 {mm.path!r} 正文 SHA-256 摘要不符：清单期望 {mm.sha256}，"
                        f"实测 {actual_sha}（对象可能被等长换版或正文损坏）。",
                        details={
                            "path": mm.path,
                            "position": i,
                            "expected_sha256": mm.sha256,
                            "actual_sha256": actual_sha,
                            "size": pm.size,
                        },
                    )

                writer.finish_member(pm)
                member_results.append(
                    {
                        "index": i,
                        "ar_name": pm.ar_name,
                        "source_path": pm.source_path,
                        "sha256": actual_sha,
                        "size": pm.size,
                        "mode": format(pm.mode, "o"),
                        "symbols": pm.symbols,
                        "bytes_read": meter.members[mm.path].bytes_read
                        if mm.path in meter.members else pm.size,
                    }
                )

            raw.flush()
            os.fsync(raw.fileno())

        archive_size = part_path.stat().st_size
        archive_sha = _sha256_file(part_path)

        # Atomic publish: temp part becomes the single published artifact.
        os.replace(part_path, final_path)
        tracker.rename(part_path, final_path)
        part_path = None
        _fsync_dir(artifacts_root)

        duration = time.perf_counter() - started
        read_report = meter.report()
        published_at = _now()

        members_meta = {
            "schema": "gst-regular-archive-members/v1",
            "library": name,
            "published_at": published_at,
            "archive_file": f"{name}.a",
            "archive_sha256": archive_sha,
            "archive_size": archive_size,
            "member_count": len(planned),
            "note": "ar_name 为 GNU ar 常规归档使用的成员基名；同名成员按原顺序保留为独立成员。"
                    "source_path 是 CI 清单/薄归档中的有序相对路径。",
            "members": member_results,
        }
        # Sidecar is a newly added conversion file too; track it before taking
        # the peak snapshot so temp+product+metadata are all accounted for.
        atomic_write_json(members_meta_path, members_meta, tracker)
        disk_report = tracker.report()

        last_success = {
            "published_at": published_at,
            "artifact_file": f"{name}.a",
            "download_url": f"/api/libraries/{name}/artifact",
            "archive_sha256": archive_sha,
            "archive_size": archive_size,
            "member_count": len(planned),
            "duration_seconds": round(duration, 4),
            "read_metrics": read_report,
            "disk_metrics": disk_report,
        }

        state = dict(prior_state or {})
        state["name"] = name
        state["schema"] = "gst-library-state/v1"
        state["updated_at"] = published_at
        state["last_success"] = last_success
        history = state.get("history")
        if not isinstance(history, list):
            history = []
        history.append(
            {
                "at": published_at, "ok": True, "code": "OK",
                "archive_sha256": archive_sha, "archive_size": archive_size,
                "object_bytes_read": meter.total_bytes,
                "peak_new_file_bytes": tracker.peak_bytes,
                "duration_seconds": round(duration, 4),
            }
        )
        state["history"] = history[-20:]
        atomic_write_json(state_path, state, tracker)
        # Final peak includes the state JSON as well.
        disk_final = tracker.report()

        append_metrics(
            artifacts_root,
            {
                "name": name, "attempt_id": attempt_id, "ok": True, "code": "OK",
                "member_count": len(planned),
                "archive_size": archive_size,
                "archive_sha256": archive_sha,
                "object_bytes_read": meter.total_bytes,
                "object_bytes_logical": read_report["object_bytes_logical"],
                "read_calls": meter.total_calls,
                "peak_new_file_bytes": tracker.peak_bytes,
                "peak_limit_bytes": config.PEAK_NEW_FILE_LIMIT,
                "peak_within_limit": tracker.peak_bytes <= config.PEAK_NEW_FILE_LIMIT,
                "duration_seconds": round(duration, 4),
            },
        )

        return {
            "ok": True,
            "library": name,
            "attempt_id": attempt_id,
            "published_at": published_at,
            "archive": {
                "filename": f"{name}.a",
                "path": str(final_path),
                "size": archive_size,
                "sha256": archive_sha,
                "download_url": f"/api/libraries/{name}/artifact",
                "members_url": f"/api/libraries/{name}/members",
            },
            "member_count": len(planned),
            "members": member_results,
            "read_metrics": read_report,
            "disk_metrics": disk_final,
            "budget": {
                "peak_new_file_bytes": tracker.peak_bytes,
                "limit_bytes": config.PEAK_NEW_FILE_LIMIT,
                "within_limit": tracker.peak_bytes <= config.PEAK_NEW_FILE_LIMIT,
            },
            "duration_seconds": round(duration, 4),
        }

    except ConversionError as err:
        if part_path is not None and part_path.exists():
            try:
                part_path.unlink()
            except OSError:
                pass
        if part_path is not None:
            tracker.discard(part_path)
        duration = time.perf_counter() - started
        _record_failure(
            artifacts_root=artifacts_root, name=name, prior_state=prior_state, err=err,
            meter=meter, tracker=tracker, duration=duration, attempt_id=attempt_id,
        )
        raise
    except OSError as exc:
        if part_path is not None and part_path.exists():
            try:
                part_path.unlink()
            except OSError:
                pass
        if part_path is not None:
            tracker.discard(part_path)
        err = ConversionError(INTERNAL_ERROR, f"转制过程中发生文件系统错误：{exc}", status=500)
        duration = time.perf_counter() - started
        _record_failure(
            artifacts_root=artifacts_root, name=name, prior_state=prior_state, err=err,
            meter=meter, tracker=tracker, duration=duration, attempt_id=attempt_id,
        )
        raise err from exc
