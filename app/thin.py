"""Parser for GNU ``ar`` thin archives (``!<thin>\\n``).

Thin archive layout produced by GNU binutils ``ar --thin rcs``:

* 8-byte magic ``!<thin>\\n``;
* the generated symbol map member named ``/`` with its (small) data embedded;
* optionally the GNU long-name table member ``//`` whose data is
  ``<name>/\\n`` records;
* one 60-byte ar header per external object member.  Unlike a regular
  archive, the external member *bytes are not embedded*: the header size field
  still records the external file size, and the next header starts immediately
  after the 60-byte header.

Header fields (all ASCII, space padded): name[16] mtime[12] uid[6] gid[6]
mode[8] size[10] end[2] (````\\n``).

Name encodings we accept:

* ``/`` and ``//`` -- the symbol map and long-name table themselves;
* ``/<digits>`` -- byte offset into the ``//`` table (GNU long names);
* ``<name>/`` padded with spaces -- inline GNU name (trailing ``/`` stripped);
* plain space-padded names.

The parser is strict about truncation and bad magic so the service can report
the exact reason.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .errors import (
    ARCHIVE_HEADER_INVALID,
    ARCHIVE_MAGIC_INVALID,
    ARCHIVE_TRUNCATED,
    ConversionError,
)

THIN_MAGIC = b"!<thin>\n"
REGULAR_MAGIC = b"!<arch>\n"
AR_MAGIC_PREFIX = b"!<"
HEADER_SIZE = 60
END_MARKER = b"`\n"

SPECIAL_SYMTAB = "/"
SPECIAL_LONGNAMES = "//"


@dataclass
class ThinMember:
    index: int                    # ordinal among external object members
    header_offset: int
    raw_name_field: bytes
    name: str                     # decoded logical path (as passed to ar)
    declared_size: int            # size field (external object size for thin)
    mode: str
    mtime: str
    uid: str
    gid: str
    is_long_reference: bool = False
    long_offset: int | None = None


@dataclass
class ThinArchive:
    magic: bytes
    members: list[ThinMember] = field(default_factory=list)
    symbol_table_size: int = 0
    long_names: bytes = b""
    header_count: int = 0


def _field(raw: bytes) -> str:
    return raw.decode("ascii", errors="replace").strip()


def _parse_int_field(value: str, what: str, offset: int) -> int:
    if value == "":
        return 0
    try:
        return int(value)
    except ValueError as exc:
        raise ConversionError(
            ARCHIVE_HEADER_INVALID,
            f"薄归档 @0x{offset:x} 的 {what} 字段不是十进制整数：{value!r}。",
        ) from exc


def _decode_long_name(long_table: bytes, ref: int, header_offset: int) -> str:
    if ref < 0 or ref >= len(long_table):
        raise ConversionError(
            ARCHIVE_HEADER_INVALID,
            f"薄归档 @0x{header_offset:x} 的长名引用 /{ref} 超出 // 表范围 "
            f"(表长 {len(long_table)})。",
        )
    nl = long_table.find(b"\n", ref)
    record = long_table[ref if nl < 0 else ref:nl if nl >= 0 else len(long_table)]
    # GNU records are "name/\n"; strip the GNU terminator slash.
    if record.endswith(b"/"):
        record = record[:-1]
    try:
        return record.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConversionError(
            ARCHIVE_HEADER_INVALID,
            f"薄归档 @0x{header_offset:x} 的长名不是有效 UTF-8：{record!r}。",
        ) from exc


def parse_thin_archive(data: bytes, source: str = "<thin>") -> ThinArchive:
    """Parse the full bytes of a thin archive into ordered external members."""
    if len(data) < 8:
        raise ConversionError(
            ARCHIVE_TRUNCATED,
            f"薄归档 {source} 过短：只有 {len(data)} 字节，连 8 字节魔数都不完整。",
            details={"source": source, "bytes": len(data)},
        )
    magic = data[:8]
    if magic != THIN_MAGIC:
        hint = "（这是普通 ar 归档魔数 !<arch>\\n，不是薄归档）" if magic == REGULAR_MAGIC else ""
        raise ConversionError(
            ARCHIVE_MAGIC_INVALID,
            f"薄归档 {source} 魔数错误：期望 {THIN_MAGIC!r}（GNU 薄归档），"
            f"实际 {magic!r}。{hint}",
            details={"source": source, "expected": THIN_MAGIC.hex(), "actual": magic.hex()},
        )

    archive = ThinArchive(magic=magic)
    offset = 8
    pending: list[tuple[int, bytes, str, int, str, str, str, str]] = []
    # tuple: header_offset, name_field, name_stripped, size, mode, mtime, uid, gid

    while offset < len(data):
        if len(data) - offset < HEADER_SIZE:
            raise ConversionError(
                ARCHIVE_TRUNCATED,
                f"薄归档 {source} 在偏移 0x{offset:x} 处截断："
                f"剩余 {len(data) - offset} 字节，不足一个 {HEADER_SIZE} 字节 ar 头。",
                details={"source": source, "offset": offset, "remaining": len(data) - offset},
            )
        header = data[offset:offset + HEADER_SIZE]
        if header[58:60] != END_MARKER:
            raise ConversionError(
                ARCHIVE_HEADER_INVALID,
                f"薄归档 {source} @0x{offset:x} 的 ar 头结束标记错误："
                f"期望 {END_MARKER!r}，实际 {header[58:60]!r}（归档可能已损坏）。",
                details={"source": source, "offset": offset, "end": header[58:60].hex()},
            )

        name_field = header[0:16]
        mtime_f = _field(header[16:28])
        uid_f = _field(header[28:34])
        gid_f = _field(header[34:40])
        mode_f = _field(header[40:48])
        size_f = _field(header[48:58])
        size = _parse_int_field(size_f, "size", offset)
        name_stripped = name_field.decode("ascii", errors="replace").strip()
        archive.header_count += 1

        embedded_len = HEADER_SIZE + size
        is_symtab = name_stripped == SPECIAL_SYMTAB
        is_longnames = name_stripped == SPECIAL_LONGNAMES

        if is_symtab or is_longnames:
            # Internal ar members carry real (small) data even in a thin archive.
            if offset + embedded_len > len(data):
                raise ConversionError(
                    ARCHIVE_TRUNCATED,
                    f"薄归档 {source} 的内部成员 {name_stripped!r} @0x{offset:x} "
                    f"声明数据 {size} 字节，但归档在其数据结束前截断。",
                    details={"source": source, "member": name_stripped, "offset": offset,
                             "declared_size": size, "file_len": len(data)},
                )
            member_data = data[offset + HEADER_SIZE:offset + HEADER_SIZE + size]
            if is_symtab:
                archive.symbol_table_size = size
            else:
                archive.long_names = member_data
            # ar pads member data to an even boundary with a '\n'.
            offset = offset + embedded_len + (size & 1)
            continue

        # External object member: no data block in a thin archive; the next
        # header begins immediately after this 60-byte header.
        pending.append((offset, name_field, name_stripped, size, mode_f, mtime_f, uid_f, gid_f))
        offset += HEADER_SIZE

    # Decode names now that the // table is available.
    for idx, (hoff, raw_field, stripped, size, mode, mtime, uid, gid) in enumerate(pending):
        is_ref = stripped.startswith("/") and len(stripped) > 1 and stripped[1:].isdigit()
        long_off: int | None = None
        if is_ref:
            long_off = int(stripped[1:])
            name = _decode_long_name(archive.long_names, long_off, hoff)
        elif stripped == "":
            raise ConversionError(
                ARCHIVE_HEADER_INVALID,
                f"薄归档 {source} 第 {idx + 1} 个外部成员 @0x{hoff:x} 名称为空。",
            )
        else:
            # Inline GNU name: "foo.o/" -> "foo.o"; plain padded names too.
            name = stripped
            if name.endswith("/"):
                name = name[:-1]
            if name.startswith("#1/"):
                raise ConversionError(
                    ARCHIVE_HEADER_INVALID,
                    f"薄归档 {source} 使用了 BSD #1/ 长名编码，本服务只支持 GNU 薄归档。",
                )
        archive.members.append(
            ThinMember(
                index=idx,
                header_offset=hoff,
                raw_name_field=raw_field,
                name=name,
                declared_size=size,
                mode=mode,
                mtime=mtime,
                uid=uid,
                gid=gid,
                is_long_reference=is_ref,
                long_offset=long_off,
            )
        )

    if not archive.members:
        raise ConversionError(
            ARCHIVE_HEADER_INVALID,
            f"薄归档 {source} 中没有任何外部 ELF 成员（只有归档索引成员）。",
        )
    return archive
