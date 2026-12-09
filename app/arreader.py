"""Reader for GNU regular archives (``!<arch>\\n``), used by self-tests.

It walks headers, decodes inline/``//`` long names and exposes each embedded
member's raw byte range.  Duplicate member names (e.g. two ``foo.o``) are
returned as separate entries in physical order.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .thin import END_MARKER, HEADER_SIZE


@dataclass
class RegularMember:
    index: int
    name: str
    header_offset: int
    data_offset: int
    size: int
    name_field: bytes
    is_symbol_table: bool = False
    is_long_table: bool = False


def read_regular_archive(path: Path | str) -> list[RegularMember]:
    data = Path(path).read_bytes()
    if data[:8] not in (b"!<arch>\n", b"!<thin>\n"):
        raise ValueError(f"not an ar archive: {path} magic={data[:8]!r}")
    members: list[RegularMember] = []
    long_table = b""
    offset = 8
    idx = 0
    while offset + HEADER_SIZE <= len(data):
        header = data[offset:offset + HEADER_SIZE]
        if header[58:60] != END_MARKER:
            raise ValueError(f"bad end marker at 0x{offset:x}: {header[58:60]!r}")
        name_field = header[0:16]
        stripped = name_field.decode("ascii", errors="replace").strip()
        size = int(header[48:58].decode().strip() or "0")
        data_offset = offset + HEADER_SIZE
        is_sym = stripped == "/"
        is_long = stripped == "//"
        if is_long:
            long_table = data[data_offset:data_offset + size]
        members.append(
            RegularMember(idx, stripped, offset, data_offset, size, name_field, is_sym, is_long)
        )
        offset = data_offset + size + (size & 1)
        idx += 1

    # Decode names after collecting the long table.
    result: list[RegularMember] = []
    obj_index = 0
    for m in members:
        if m.is_symbol_table or m.is_long_table:
            continue
        stripped = m.name
        if stripped.startswith("/") and len(stripped) > 1 and stripped[1:].isdigit():
            ref = int(stripped[1:])
            nl = long_table.find(b"\n", ref)
            rec = long_table[ref:nl if nl >= 0 else len(long_table)]
            if rec.endswith(b"/"):
                rec = rec[:-1]
            name = rec.decode("utf-8")
        else:
            name = stripped[:-1] if stripped.endswith("/") else stripped
        m.name = name
        m.index = obj_index
        obj_index += 1
        result.append(m)
    return result


def read_member_bytes(archive_path: Path | str, member: RegularMember) -> bytes:
    data = Path(archive_path).read_bytes()
    return data[member.data_offset:member.data_offset + member.size]
