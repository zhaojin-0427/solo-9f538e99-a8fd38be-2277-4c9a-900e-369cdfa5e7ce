"""Minimal ELF relocatable-object reader.

The converter only accepts ELF ``ET_REL`` object files (``.o``).  We need two
things from each object:

1. the ``\\x7fELF`` magic / class / endianness / ``e_type == ET_REL`` check;
2. the ordered list of *defined global/weak* symbol names used to build the
   GNU archive symbol map (``/`` member) of the output regular archive.

Only the ELF headers, section headers, symbol tables and their string tables
are read here; the object body is streamed later (and hashed) by the
converter.  All reads go through :class:`app.meter.MeteredReader` so they are
counted as object bytes read.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from .errors import ConversionError, OBJECT_NOT_ELF
from .meter import MeteredReader

ELF_MAGIC = b"\x7fELF"

ET_REL = 1
SHN_UNDEF = 0
SHN_COMMON = 0xFFF

STB_LOCAL = 0
STB_GLOBAL = 1
STB_WEAK = 2
STB_GNU_UNIQUE = 10

SHT_SYMTAB = 2


@dataclass
class ElfInfo:
    is_elf: bool
    elf_class: int          # 1 = 32-bit, 2 = 64-bit
    little_endian: bool
    machine: int
    symbols: list[str]      # defined global/weak symbol names, in .symtab order


def _read_exact(reader: MeteredReader, n: int) -> bytes:
    data = reader.read(n)
    if len(data) != n:
        raise ConversionError(
            OBJECT_NOT_ELF,
            f"ELF 元数据读取不完整：需要 {n} 字节，实际 {len(data)} 字节。",
        )
    return data


def _cstr(buf: bytes, offset: int) -> str:
    end = buf.find(b"\x00", offset)
    if end < 0:
        end = len(buf)
    return buf[offset:end].decode("utf-8", errors="replace")


def read_elf_info(reader: MeteredReader) -> ElfInfo:
    """Read ELF metadata and defined global symbols from a metered object."""
    reader.seek(0)
    ident = _read_exact(reader, 16)
    if ident[:4] != ELF_MAGIC:
        raise ConversionError(
            OBJECT_NOT_ELF,
            "对象魔数错误：不是 ELF 文件（缺少 \\x7fELF 标识）；本转制仅处理 ELF .o。",
            details={"magic_hex": ident[:8].hex()},
        )
    elf_class = ident[4]
    data_enc = ident[5]
    if elf_class not in (1, 2) or data_enc not in (1, 2):
        raise ConversionError(
            OBJECT_NOT_ELF,
            f"不支持的 ELF 类别/字节序：EI_CLASS={elf_class} EI_DATA={data_enc}。",
        )
    le = data_enc == 1
    endian = "<" if le else ">"

    if elf_class == 2:  # ELF64
        hdr = _read_exact(reader, 48)  # bytes 16..63 of Ehdr
        (e_type, e_machine, _e_version, _e_entry, _e_phoff,
         e_shoff, _e_flags, _e_ehsize, _e_phentsize, _e_phnum,
         e_shentsize, e_shnum, e_shstrndx) = struct.unpack(
            endian + "HHIQQQIHHHHHH", hdr
        )
        sh_fmt = endian + "IIQQQQIIQQ"
        sh_size = 64
        sym_fmt = endian + "IBBHQQ"  # st_name, st_info, st_other, st_shndx, st_value, st_size
        sym_size = 24
    else:  # ELF32
        hdr = _read_exact(reader, 36)  # bytes 16..51 of Ehdr
        (e_type, e_machine, _e_version, _e_entry, _e_phoff,
         e_shoff, _e_flags, _e_ehsize, _e_phentsize, _e_phnum,
         e_shentsize, e_shnum, e_shstrndx) = struct.unpack(
            endian + "HHIIIIIHHHHHH", hdr
        )
        sh_fmt = endian + "IIIIIIIIII"
        sh_size = 40
        sym_fmt = endian + "IIIBBH"  # st_name, st_value, st_size, st_info, st_other, st_shndx
        sym_size = 16

    if e_type != ET_REL:
        raise ConversionError(
            OBJECT_NOT_ELF,
            f"对象不是可重定位 ELF .o（e_type={e_type}，期望 ET_REL=1）。",
            details={"e_type": e_type, "machine": e_machine},
        )

    if e_shoff == 0 or e_shnum == 0:
        # A valid ET_REL without section headers is unusable for our index.
        return ElfInfo(True, elf_class, le, e_machine, [])

    reader.seek(e_shoff)
    sh_table = _read_exact(reader, e_shnum * e_shentsize)
    sections = []
    for i in range(e_shnum):
        fields = struct.unpack(sh_fmt, sh_table[i * e_shentsize:(i + 1) * e_shentsize])
        if elf_class == 2:
            (sh_name, sh_type, _flags, _addr, sh_offset, sh_size,
             sh_link, sh_info, _align, _entsize) = fields
        else:
            (sh_name, sh_type, _flags, _addr, sh_offset, sh_size,
             sh_link, sh_info, _align, _entsize) = fields
        sections.append(
            {"name": sh_name, "type": sh_type, "offset": sh_offset,
             "size": sh_size, "link": sh_link, "info": sh_info}
        )

    symbols: list[str] = []
    for sec in sections:
        if sec["type"] != SHT_SYMTAB:
            continue
        strtab = sections[sec["link"]] if sec["link"] < len(sections) else None
        if strtab is None or strtab["size"] == 0:
            continue
        reader.seek(strtab["offset"])
        strtab_bytes = _read_exact(reader, strtab["size"])
        reader.seek(sec["offset"])
        symtab_bytes = _read_exact(reader, sec["size"])
        count = sec["size"] // sym_size
        for i in range(count):
            raw = symtab_bytes[i * sym_size:(i + 1) * sym_size]
            if elf_class == 2:
                st_name, st_info, _st_other, st_shndx, _value, _size = struct.unpack(sym_fmt, raw)
            else:
                st_name, _value, _size, st_info, _st_other, st_shndx = struct.unpack(sym_fmt, raw)
            bind = st_info >> 4
            if bind not in (STB_GLOBAL, STB_WEAK, STB_GNU_UNIQUE):
                continue
            if st_shndx == SHN_UNDEF:
                continue  # undefined reference, not a definition
            name = _cstr(strtab_bytes, st_name)
            if name:
                symbols.append(name)

    return ElfInfo(True, elf_class, le, e_machine, symbols)
