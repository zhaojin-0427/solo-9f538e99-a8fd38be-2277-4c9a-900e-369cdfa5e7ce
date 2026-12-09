"""Streaming writer for a GNU regular (``!<arch>\\n``) archive.

The output preserves each ELF object's raw bytes and the archive order.
Members are named with their *basename*, exactly like GNU ``ar`` does when
creating a regular archive from ``dirA/foo.o`` + ``dirB/foo.o``: both get the
header name ``foo.o/`` and are kept as separate members.  Duplicate names are
therefore supported, and the generated big-endian symbol map contains one
entry per defined global symbol per member (duplicate competing symbols get
distinct offsets in member order), so GNU ld resolves a competing symbol to
the first member -- the originally preferred object.

Layout is computed before any payload byte is written, which lets us emit the
symbol map (the conventional first ``/`` member) up front while still copying
each object exactly once in a streaming pass.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from .meter import TrackedWriter

AR_MAGIC = b"!<arch>\n"
HEADER_SIZE = 60
END_MARKER = b"`\n"


@dataclass
class OutputMember:
    index: int
    source_path: str          # ordered CI path (provenance / sidecar)
    ar_name: str              # basename used as the ar member name
    size: int                 # exact object byte count
    mode: int                 # file mode & 0o777
    symbols: list[str]        # defined global symbols, in ELF order
    header_offset: int = 0
    name_field: bytes = b""
    long_name_offset: int | None = None


def ar_basename(path: str) -> str:
    # Member paths always use '/' as produced by the sample/CI on Linux; also
    # tolerate Windows separators defensively.
    return path.replace("\\", "/").rstrip("/").split("/")[-1] or path


def _ar_header(name_field: bytes, mtime: str, uid: str, gid: str,
               mode: str, size: int) -> bytes:
    def field(value: str, width: int) -> bytes:
        encoded = value.encode("ascii", errors="replace")
        if len(encoded) > width:
            encoded = encoded[:width]
        return encoded.ljust(width, b" ")

    if len(name_field) != 16:
        raise ValueError("ar name field must be exactly 16 bytes")
    return (
        name_field
        + field(mtime, 12)
        + field(uid, 6)
        + field(gid, 6)
        + field(mode, 8)
        + field(str(size), 10)
        + END_MARKER
    )


def _gnu_name_field(name: str, long_table: bytes) -> tuple[bytes, int | None, bytes]:
    """Return (16-byte name field, long-table offset or None, long-table record)."""
    raw = name.encode("utf-8")
    inline = raw + b"/"
    if len(inline) <= 16:
        return inline.ljust(16, b" "), None, b""
    offset = len(long_table)
    record = raw + b"/\n"
    ref = ("/" + str(offset)).encode("ascii").ljust(16, b" ")
    if len(ref) != 16:
        # Extremely long table offset; the numeric reference itself must fit.
        raise ValueError(f"long name reference too long: /{offset}")
    return ref, offset, record


def build_layout(members: list[OutputMember]) -> tuple[bytes, bytes, list[int]]:
    """Compute name fields, long-name table and every member header offset.

    Returns ``(armap_data_without_offsets? ...)`` -- actually returns the final
    symbol-map data (offsets filled), the long-name table and header offsets.
    """
    # First pass: encode names and build the long name table.
    long_table = bytearray()
    for m in members:
        field_bytes, long_off, record = _gnu_name_field(m.ar_name, bytes(long_table))
        m.name_field = field_bytes
        m.long_name_offset = long_off
        if record:
            long_table.extend(record)

    long_table_bytes = bytes(long_table)

    # Symbol entries in member order / ELF symbol order.
    sym_entries: list[tuple[int, str]] = []
    for m in members:
        for sym in m.symbols:
            sym_entries.append((m.index, sym))

    n_sym = len(sym_entries)
    # Place the armap and optional // table to compute member header offsets.
    cursor = len(AR_MAGIC)
    armap_header_offset = cursor
    # armap size is independent of offset values: 4 (count) + 4*N + names.
    names_blob = b"".join(sym.encode("utf-8") + b"\x00" for _, sym in sym_entries)
    armap_size = 4 + 4 * n_sym + len(names_blob)
    cursor += HEADER_SIZE + armap_size + (armap_size & 1)  # header + data + even pad

    long_header_offset: int | None = None
    if long_table_bytes:
        long_header_offset = cursor
        cursor += HEADER_SIZE + len(long_table_bytes) + (len(long_table_bytes) & 1)

    header_offsets: list[int] = []
    for m in members:
        m.header_offset = cursor
        header_offsets.append(cursor)
        cursor += HEADER_SIZE + m.size + (m.size & 1)

    offset_by_member = {m.index: m.header_offset for m in members}
    armap = struct.pack(">I", n_sym)
    armap += b"".join(struct.pack(">I", offset_by_member[mi]) for mi, _ in sym_entries)
    armap += names_blob
    assert len(armap) == armap_size
    return armap, long_table_bytes, header_offsets


class ArchiveWriter:
    """Sequential archive writer over a tracked binary output.

    The on-disk layout is the standard interleaved one:
    ``magic / [armap member] / [long-name table] / (member header + payload +
    pad)*``.  Arm map offsets are precomputed by :func:`build_layout` against
    exactly this sequence, so :meth:`write_prefix` must be followed by
    :meth:`write_member_header` + payload + :meth:`finish_member` per member.
    """

    def __init__(self, out: TrackedWriter) -> None:
        self.out = out
        self.bytes_written = 0
        self._armap: bytes | None = None
        self._long_table: bytes = b""

    def _write(self, data: bytes) -> None:
        self.out.write(data)
        self.bytes_written += len(data)

    def prepare(self, members: list[OutputMember]) -> None:
        """Compute name fields and armap offsets (mutates member records)."""
        self._armap, self._long_table, _offsets = build_layout(members)

    def write_prefix(self, members: list[OutputMember]) -> None:
        """Write magic, symbol map and optional long-name table."""
        if self._armap is None:
            self.prepare(members)
        assert self._armap is not None
        armap = self._armap
        long_table = self._long_table

        self._write(AR_MAGIC)
        # Symbol map member "/" -- fields mirror GNU ar (zeros).
        self._write(_ar_header(b"/".ljust(16, b" "), "0", "0", "0", "0", len(armap)))
        self._write(armap)
        if len(armap) & 1:
            self._write(b"\n")

        if long_table:
            self._write(_ar_header(b"//".ljust(16, b" "), "", "", "", "", len(long_table)))
            self._write(long_table)
            if len(long_table) & 1:
                self._write(b"\n")

    def write_member_header(self, m: OutputMember) -> None:
        """Write the 60-byte ar header immediately before this member's data."""
        mode_str = format(m.mode & 0o777, "o")
        self._write(_ar_header(m.name_field, "0", "0", "0", mode_str, m.size))

    def write_payload_chunk(self, chunk: bytes) -> None:
        self._write(chunk)

    def finish_member(self, m: OutputMember) -> None:
        if m.size & 1:
            # ar pads odd-length member data with a single '\n'.
            self._write(b"\n")
