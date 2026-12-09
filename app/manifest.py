"""CI manifest loading and cross-checking against the thin archive."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .errors import MANIFEST_INVALID, MANIFEST_MISMATCH, ConversionError
from .thin import ThinMember

SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


@dataclass
class ManifestMember:
    path: str
    sha256: str
    size: int | None = None


@dataclass
class Manifest:
    source: Path
    members: list[ManifestMember]
    library: str | None = None
    schema: str | None = None


def find_thin_archive(lib_dir: Path, name: str) -> Path:
    candidates = [
        lib_dir / "archive" / f"lib{name}.a",
        lib_dir / "thin" / f"lib{name}.a",
        lib_dir / f"lib{name}.a",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    for glob_dir in ("archive", "thin", "."):
        d = lib_dir / glob_dir
        if d.is_dir():
            archives = sorted(d.glob("*.a"))
            if archives:
                # Prefer a name containing the library key.
                for a in archives:
                    if name in a.stem:
                        return a
                return archives[0]
    raise ConversionError(
        "INPUT_NOT_FOUND",
        f"库 {name!r} 的目录 {lib_dir} 下找不到 GNU 薄归档 (*.a)。",
        details={"lib_dir": str(lib_dir)},
        status=422,
    )


def find_manifest(lib_dir: Path) -> Path:
    for cand in (lib_dir / "ci" / "manifest.json", lib_dir / "manifest.json",
                 lib_dir / "ci" / "manifest.txt", lib_dir / "manifest.txt"):
        if cand.is_file():
            return cand
    raise ConversionError(
        "INPUT_NOT_FOUND",
        f"库目录 {lib_dir} 下找不到 CI 有序成员清单（ci/manifest.json）。",
        details={"lib_dir": str(lib_dir)},
        status=422,
    )


def load_manifest(path: Path) -> Manifest:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ConversionError(MANIFEST_INVALID, f"清单无法读取：{path}：{exc}") from exc

    members: list[ManifestMember] = []
    library: str | None = None
    schema: str | None = None

    if path.suffix.lower() == ".txt":
        # sha256sum-style ordered lines: "<64 hex>  <path>" (two spaces also ok)
        for lineno, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 1)
            if len(parts) != 2 or not SHA256_RE.match(parts[0]):
                raise ConversionError(
                    MANIFEST_INVALID,
                    f"文本清单 {path} 第 {lineno} 行不是 '<sha256>  <path>' 形式。",
                    details={"line": lineno, "content": line[:120]},
                )
            members.append(ManifestMember(path=parts[1].strip(), sha256=parts[0].lower()))
    else:
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConversionError(
                MANIFEST_INVALID, f"清单 {path} 不是合法 JSON：{exc}"
            ) from exc
        if not isinstance(doc, dict):
            raise ConversionError(MANIFEST_INVALID, f"清单 {path} 顶层必须是 JSON 对象。")
        schema = doc.get("schema") or doc.get("format")
        library = doc.get("library") or doc.get("name")
        raw_members = doc.get("members") or doc.get("files")
        if not isinstance(raw_members, list) or not raw_members:
            raise ConversionError(
                MANIFEST_INVALID,
                f"清单 {path} 缺少非空的 ordered 'members' 数组（每项含 path 与 sha256）。",
            )
        for i, item in enumerate(raw_members):
            if not isinstance(item, dict):
                raise ConversionError(MANIFEST_INVALID, f"清单成员 #{i} 不是对象。")
            mpath = item.get("path") or item.get("name")
            digest = item.get("sha256") or item.get("sha256_hex") or item.get("digest")
            if not isinstance(mpath, str) or not mpath:
                raise ConversionError(MANIFEST_INVALID, f"清单成员 #{i} 缺少字符串 path。")
            if not isinstance(digest, str) or not SHA256_RE.match(digest):
                raise ConversionError(
                    MANIFEST_INVALID,
                    f"清单成员 {mpath!r} 的 sha256 不是 64 位十六进制。",
                    details={"member": mpath},
                )
            size = item.get("size") or item.get("bytes")
            if size is not None:
                if not isinstance(size, int) or size < 0:
                    raise ConversionError(MANIFEST_INVALID, f"清单成员 {mpath!r} 的 size 非法。")
            members.append(ManifestMember(path=mpath, sha256=digest.lower(), size=size))

    if not members:
        raise ConversionError(MANIFEST_INVALID, f"清单 {path} 没有任何成员。")
    return Manifest(source=path, members=members, library=library, schema=schema)


def resolve_member_path(lib_dir: Path, rel_path: str) -> Path:
    """Resolve a manifest/archive member path inside the read-only library dir.

    Absolute paths and ``..`` escapes are rejected as manifest mismatches so a
    crafted清单 cannot point the converter outside the build volume.
    """
    if not rel_path or "\x00" in rel_path:
        raise ConversionError(MANIFEST_MISMATCH, f"非法成员路径：{rel_path!r}。")
    p = Path(rel_path)
    if p.is_absolute() or rel_path.startswith(("/", "\\")):
        raise ConversionError(
            MANIFEST_MISMATCH,
            f"成员路径必须是相对于库目录的相对路径，拒绝绝对路径 {rel_path!r}。",
            details={"path": rel_path},
        )
    lib_root = lib_dir.resolve()
    resolved = (lib_dir / p).resolve()
    try:
        resolved.relative_to(lib_root)
    except ValueError as exc:
        raise ConversionError(
            MANIFEST_MISMATCH,
            f"成员路径 {rel_path!r} 解析后逃出了构建卷库目录 {lib_root}。",
            details={"path": rel_path, "resolved": str(resolved)},
        ) from exc
    return resolved


def normalize_archive_member_name(raw_name: str, thin_base: Path, lib_root: Path) -> str:
    """Express a thin-archive member name as a path relative to the library dir.

    GNU ar records thin member paths relative to the *directory containing the
    thin archive*: an archive at ``<lib>/archive/lib.a`` created with members
    ``objects/a.o`` stores ``../objects/a.o`` in its long-name table, while an
    archive at the library root stores ``objects/a.o``.  The CI manifest paths
    are relative to the library directory, so reconcile the two bases here.
    Missing files still resolve lexically (``resolve(strict=False)``).
    """
    p = Path(raw_name)
    if p.is_absolute():
        resolved = p.resolve()
    else:
        resolved = (thin_base / p).resolve()
    try:
        return resolved.relative_to(lib_root.resolve()).as_posix()
    except ValueError:
        return raw_name.replace("\\", "/")


def cross_check(
    thin_members: list[ThinMember],
    manifest: Manifest,
    lib_dir: Path,
    thin_base: Path | None = None,
) -> list[tuple[ThinMember, ManifestMember, Path]]:
    """Verify ordered paths/count/sizes and resolve object paths.

    Returns parallel triples ``(thin_member, manifest_member, object_path)`` in
    canonical order (the manifest order, which the archive order must equal).
    Thin member names are normalized against ``thin_base`` (the thin archive's
    parent directory) before comparison with manifest paths.
    """
    mlist = manifest.members
    if len(thin_members) != len(mlist):
        raise ConversionError(
            MANIFEST_MISMATCH,
            "薄归档成员数与 CI 清单成员数不一致（成员清单不符）。",
            details={
                "archive_member_count": len(thin_members),
                "manifest_member_count": len(mlist),
                "archive_order": [m.name for m in thin_members],
                "manifest_order": [m.path for m in mlist],
            },
        )

    thin_base = thin_base or lib_dir
    lib_root = lib_dir.resolve()
    normalized = [normalize_archive_member_name(m.name, thin_base, lib_root) for m in thin_members]

    pairs: list[tuple[ThinMember, ManifestMember, Path]] = []
    for i, (tm, mm) in enumerate(zip(thin_members, mlist)):
        archive_rel = normalized[i]
        if archive_rel != mm.path:
            raise ConversionError(
                MANIFEST_MISMATCH,
                f"第 {i + 1} 个成员顺序/路径不符：薄归档成员 {tm.name!r} "
                f"(归一化 {archive_rel!r})，CI 清单为 {mm.path!r}。"
                f"清单必须与薄归档的有序成员路径一致（路径基准差异已按归档目录归一化）。",
                details={
                    "position": i,
                    "archive_raw_path": tm.name,
                    "archive_normalized_path": archive_rel,
                    "manifest_path": mm.path,
                    "archive_order_raw": [m.name for m in thin_members],
                    "archive_order_normalized": normalized,
                    "manifest_order": [m.path for m in mlist],
                },
            )
        if mm.size is not None and tm.declared_size and mm.size != tm.declared_size:
            raise ConversionError(
                MANIFEST_MISMATCH,
                f"成员 {mm.path!r} 的尺寸在薄归档头({tm.declared_size})与清单({mm.size})中不一致。",
                details={"path": mm.path, "archive_size": tm.declared_size, "manifest_size": mm.size},
            )
        obj_path = resolve_member_path(lib_dir, mm.path)
        pairs.append((tm, mm, obj_path))
    return pairs
