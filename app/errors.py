"""Typed conversion failures with stable machine-readable reason codes."""

from __future__ import annotations

from typing import Any


class ConversionError(Exception):
    """A conversion could not be completed.

    ``code`` is the stable reason code returned to the integration station;
    ``status`` is the HTTP status used by the API layer.
    """

    def __init__(
        self,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        status: int = 422,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.status = status

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}


class LibraryNotFound(ConversionError):
    def __init__(self, name: str, volume: str) -> None:
        super().__init__(
            "LIBRARY_NOT_FOUND",
            f"未在构建卷 {volume} 下找到库 {name!r} 的目录 "
            f"(期望布局 {volume}/libraries/{name}/)。",
            {"library": name, "build_volume": volume},
            status=404,
        )


class ArtifactNotFound(ConversionError):
    def __init__(self, name: str) -> None:
        super().__init__(
            "ARTIFACT_NOT_FOUND",
            f"库 {name!r} 还没有成功发布的成品 .a，无法下载。",
            {"library": name},
            status=404,
        )


# Stable reason codes required by the task specification.
ARCHIVE_MAGIC_INVALID = "ARCHIVE_MAGIC_INVALID"
ARCHIVE_TRUNCATED = "ARCHIVE_TRUNCATED"
ARCHIVE_HEADER_INVALID = "ARCHIVE_HEADER_INVALID"
MANIFEST_INVALID = "MANIFEST_INVALID"
MANIFEST_MISMATCH = "MANIFEST_MISMATCH"
OBJECT_MISSING = "OBJECT_MISSING"
OBJECT_NOT_ELF = "OBJECT_NOT_ELF"
DIGEST_MISMATCH = "DIGEST_MISMATCH"
INPUT_NOT_FOUND = "INPUT_NOT_FOUND"
INTERNAL_ERROR = "INTERNAL_ERROR"
