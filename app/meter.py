"""Byte metering for object reads and peak new-file accounting.

Two independent measurements are kept:

* :class:`ReadMeter` counts every byte returned by ``read()`` calls on object
  files.  Re-reads (ELF index scans, header seeks, the full streaming body
  copy) are all counted -- the task explicitly says re-reads count.
* :class:`PeakByteTracker` tracks the aggregate size of files *newly created by
  one conversion* (the temp archive part, the archive after atomic rename and
  the small metadata files) and records the peak total.  A temp part that is
  renamed into the published artifact is the same inode and is counted once.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO


@dataclass
class MemberReadStats:
    path: str
    bytes_read: int = 0
    logical_size: int = 0
    read_calls: int = 0
    phases: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "path": self.path,
            "bytes_read": self.bytes_read,
            "logical_size": self.logical_size,
            "read_calls": self.read_calls,
            "phase_bytes": dict(sorted(self.phases.items())),
        }


class ReadMeter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.total_bytes = 0
        self.total_calls = 0
        self.members: dict[str, MemberReadStats] = {}

    def record(self, path: str, n: int, phase: str) -> None:
        if n <= 0:
            return
        with self._lock:
            self.total_bytes += n
            self.total_calls += 1
            stats = self.members.get(path)
            if stats is None:
                stats = MemberReadStats(path=path)
                self.members[path] = stats
            stats.bytes_read += n
            stats.read_calls += 1
            stats.phases[phase] = stats.phases.get(phase, 0) + n

    def set_logical_size(self, path: str, size: int) -> None:
        with self._lock:
            stats = self.members.get(path)
            if stats is None:
                stats = MemberReadStats(path=path)
                self.members[path] = stats
            stats.logical_size = size

    def report(self) -> dict:
        with self._lock:
            return {
                "object_bytes_read": self.total_bytes,
                "object_read_calls": self.total_calls,
                "object_bytes_logical": sum(m.logical_size for m in self.members.values()),
                "by_member": [m.as_dict() for m in self.members.values()],
                "counting_rule": (
                    "Every byte returned by read() on an ELF object is counted, "
                    "including ELF index reads and any re-reads."
                ),
            }


class MeteredReader:
    """Binary file wrapper that meters actual bytes read."""

    def __init__(self, path: Path | str, meter: ReadMeter, member_path: str, phase: str):
        self._path = str(path)
        self._f: BinaryIO = open(path, "rb")  # noqa: SIM115 - closed by caller/context
        self._meter = meter
        self._member_path = member_path
        self._phase = phase

    def read(self, n: int = -1) -> bytes:
        data = self._f.read(n)
        if data:
            self._meter.record(self._member_path, len(data), self._phase)
        return data

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._f.seek(offset, whence)

    def tell(self) -> int:
        return self._f.tell()

    def close(self) -> None:
        self._f.close()

    def __enter__(self) -> "MeteredReader":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class PeakByteTracker:
    """Tracks the live aggregate size of newly created conversion files."""

    def __init__(self) -> None:
        self._sizes: dict[str, int] = {}
        self.peak_bytes = 0
        self.peak_snapshot: dict[str, int] = {}

    def _recompute(self) -> None:
        total = sum(self._sizes.values())
        if total > self.peak_bytes:
            self.peak_bytes = total
            self.peak_snapshot = dict(self._sizes)

    def add_written(self, path: str | Path, n: int) -> None:
        key = str(path)
        self._sizes[key] = self._sizes.get(key, 0) + n
        self._recompute()

    def set_size(self, path: str | Path, size: int) -> None:
        self._sizes[str(path)] = size
        self._recompute()

    def rename(self, old: str | Path, new: str | Path) -> None:
        old_k, new_k = str(old), str(new)
        if old_k in self._sizes:
            self._sizes[new_k] = self._sizes.pop(old_k)
        self._recompute()

    def discard(self, path: str | Path) -> None:
        self._sizes.pop(str(path), None)
        self._recompute()

    def current_total(self) -> int:
        return sum(self._sizes.values())

    def report(self) -> dict:
        return {
            "peak_new_file_bytes": self.peak_bytes,
            "peak_new_file_mib": round(self.peak_bytes / (1024 * 1024), 3),
            "peak_files": {k: v for k, v in sorted(self.peak_snapshot.items())},
        }


class TrackedWriter:
    """Binary writer that reports every written byte to a PeakByteTracker."""

    def __init__(self, f: BinaryIO, tracker: PeakByteTracker, path: Path | str):
        self._f = f
        self._tracker = tracker
        self._path = str(path)

    def write(self, data: bytes) -> int:
        n = self._f.write(data)
        if n:
            self._tracker.add_written(self._path, n)
        return n

    def flush(self) -> None:
        self._f.flush()

    def fileno(self) -> int:
        return self._f.fileno()

    def close(self) -> None:
        self._f.close()
