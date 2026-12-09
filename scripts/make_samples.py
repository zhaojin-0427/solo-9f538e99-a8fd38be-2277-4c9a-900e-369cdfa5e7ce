#!/usr/bin/env python3
"""Generate the reference build-volume sample package for GST conversion.

Produces under <repo>/build-volume/libraries/:

* ``sample128``  -- 16 real ELF .o objects whose big sections total 128 MiB
                    (8 MiB x 16), a GNU thin archive and a SHA-256 manifest;
* ``dupnames``   -- two ELF .o both named ``foo.o`` from objects/dirA and
                    objects/dirB, defining unique symbols plus a competing
                    ``who`` (A=100 first / B=200 second);
* ``badmagic``   -- thin archive with corrupted magic (seeds a good artifact);
* ``truncated``  -- thin archive cut after 24 bytes (seeds a good artifact);
* ``ordermismatch`` -- thin member order differs from the CI manifest order;
* ``missingobject`` -- manifest+thin reference an object that is then removed;
* ``swaplast``   -- the LAST object is replaced by a same-length different
                    build after the manifest SHA-256 was recorded.

For every failure library a known-good conversion is published into
<repo>/artifacts/<name>.a first, so the station can download the last release
even though the shipped volume state is the failing variant.

Only the Python standard library plus system gcc/as/ar are needed to generate
the volume; the seeding step imports the project converter (pure-Python path).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

VOL = ROOT / "build-volume"
LIBS = VOL / "libraries"
ART = ROOT / "artifacts"

CC = os.environ.get("CC", "gcc")
AS = os.environ.get("AS", "as")
AR = os.environ.get("AR", "ar")

BIG_MEMBER_COUNT = 16
BIG_CHUNK = 8 * 1024 * 1024  # 8 MiB per object -> 128 MiB total payload


def run(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    print("  $", " ".join(str(c) for c in cmd), f"(cwd={cwd})" if cwd else "")
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if check and proc.returncode != 0:
        print(proc.stdout)
        raise SystemExit(f"command failed ({proc.returncode}): {cmd}")
    return proc


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def make_manifest(lib_dir: Path, entries: list[tuple[str, Path]]) -> dict:
    members = []
    for rel, obj in entries:
        members.append({"path": rel, "sha256": sha256_file(obj), "size": obj.stat().st_size})
    doc = {
        "schema": "gst-ci-manifest/v1",
        "library": lib_dir.name,
        "ordered": True,
        "note": "CI 留下的有序成员路径与 SHA-256 清单；顺序必须与 GNU 薄归档外部成员一致。",
        "members": members,
    }
    write_json(lib_dir / "ci" / "manifest.json", doc)
    return doc


def make_thin(lib_dir: Path, lib_name: str, rel_paths: list[str]) -> Path:
    archive_dir = lib_dir / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    thin = archive_dir / f"lib{lib_name}.a"
    if thin.exists():
        thin.unlink()
    run([AR, "--thin", "rcs", str(thin.relative_to(lib_dir))] + rel_paths, cwd=lib_dir)
    return thin


def compile_c(lib_dir: Path, rel_c: str, rel_o: str, source: str, flags: list[str] | None = None) -> Path:
    c_path = lib_dir / rel_c
    o_path = lib_dir / rel_o
    c_path.parent.mkdir(parents=True, exist_ok=True)
    o_path.parent.mkdir(parents=True, exist_ok=True)
    c_path.write_text(source, encoding="utf-8")
    cmd = [CC, "-c", "-O0"] + (flags or []) + [str(c_path.relative_to(lib_dir)), "-o", str(o_path.relative_to(lib_dir))]
    run(cmd, cwd=lib_dir)
    return o_path


def seed_good_artifact(name: str) -> None:
    """Run the real converter engine against the current (good at this point) lib dir."""
    from app.converter import convert_library

    lib_dir = LIBS / name
    print(f"  seeding last-good artifact for {name} via converter engine ...")
    report = convert_library(lib_dir=lib_dir, artifacts_root=ART, name=name)
    print(f"  seeded {ART / (name + '.a')} size={report['archive']['size']} "
          f"members={report['member_count']} reads={report['read_metrics']['object_bytes_read']}")


# --------------------------------------------------------------------------- #
# Sample 1: 128 MiB of real ELF objects
# --------------------------------------------------------------------------- #
def build_sample128() -> int:
    name = "sample128"
    lib = LIBS / name
    (lib / "objects").mkdir(parents=True)
    total = 0
    entries: list[tuple[str, Path]] = []
    for i in range(BIG_MEMBER_COUNT):
        rel_s = f"src/m{i:02d}.s"
        rel_o = f"objects/m{i:02d}.o"
        s_path = lib / rel_s
        s_path.parent.mkdir(parents=True, exist_ok=True)
        # Each object: an 8 MiB PROGBITS section (deterministic zero fill) with
        # a GLOBAL object symbol, plus a tiny global function for the armap.
        s_path.write_text(
            f'.section .bigdata,"aw",@progbits\n'
            f'.globl big_part_{i:02d}\n'
            f'.type big_part_{i:02d},@object\n'
            f'big_part_{i:02d}:\n'
            f'.zero {BIG_CHUNK}\n'
            f'.size big_part_{i:02d}, {BIG_CHUNK}\n'
            f'.text\n'
            f'.globl part_{i:02d}_fn\n'
            f'.type part_{i:02d}_fn,@function\n'
            f'part_{i:02d}_fn:\n'
            f'    mov ${i & 0x7f},%eax\n'
            f'    ret\n'
            f'.size part_{i:02d}_fn, .-part_{i:02d}_fn\n'
            f'.section .note.GNU-stack,"",@progbits\n',
            encoding="utf-8",
        )
        o_path = lib / rel_o
        run([AS, str(s_path.relative_to(lib)), "-o", str(o_path.relative_to(lib))], cwd=lib)
        total += o_path.stat().st_size
        entries.append((rel_o, o_path))
    make_manifest(lib, entries)
    make_thin(lib, name, [rel for rel, _ in entries])
    print(f"  sample128 object total = {total} bytes = {total / 1048576:.3f} MiB "
          f"across {len(entries)} objects")
    # Seed the good 128 MiB artifact too, so `setup.sh` alone leaves a
    # downloadable product (the /docs conversion still re-runs and meters it).
    seed_good_artifact(name)
    return total


# --------------------------------------------------------------------------- #
# Sample 2: two same-basename members from different directories
# --------------------------------------------------------------------------- #
def build_dupnames() -> None:
    name = "dupnames"
    lib = LIBS / name
    src_a = r'''
/* Preferred (first in archive order) same-named member: objects/dirA/foo.o */
int a_only(void) { return 1; }
int who(void)      { return 100; }
'''
    src_b = r'''
/* Second same-named member: objects/dirB/foo.o */
int b_only(void) { return 2; }
int who(void)    { return 200; }
'''
    oa = compile_c(lib, "objects/dirA/foo.c", "objects/dirA/foo.o", src_a)
    ob = compile_c(lib, "objects/dirB/foo.c", "objects/dirB/foo.o", src_b)
    entries = [("objects/dirA/foo.o", oa), ("objects/dirB/foo.o", ob)]
    make_manifest(lib, entries)
    make_thin(lib, name, [p for p, _ in entries])
    # Seed the good duplicate-name artifact so the compose ldtest profile can
    # run `docker compose --profile ldtest run --rm ldtest` right after setup.
    seed_good_artifact(name)


# --------------------------------------------------------------------------- #
# Failure samples (each starts as a correct library, seeds a good artifact,
# then is mutated into the failing shipped state)
# --------------------------------------------------------------------------- #
def _small_object(lib: Path, rel: str, fn: str, value: int) -> Path:
    source = f"int {fn}(void) {{ return {value}; }}\n"
    return compile_c(lib, str(Path(rel).with_suffix(".c")), rel, source)


def build_badmagic() -> None:
    name = "badmagic"
    lib = LIBS / name
    o0 = _small_object(lib, "objects/a.o", "badmagic_a", 1)
    o1 = _small_object(lib, "objects/b.o", "badmagic_b", 2)
    entries = [("objects/a.o", o0), ("objects/b.o", o1)]
    make_manifest(lib, entries)
    thin = make_thin(lib, name, [p for p, _ in entries])
    seed_good_artifact(name)
    # Corrupt the archive magic entirely.
    thin.write_bytes(b"NOT-A-GNU-THIN-ARCHIVE\n")
    print(f"  mutated {thin} -> bad magic")


def build_truncated() -> None:
    name = "truncated"
    lib = LIBS / name
    objs = []
    for i in range(3):
        objs.append(_small_object(lib, f"objects/part{i}.o", f"trunc_part{i}", i + 1))
    entries = [(f"objects/part{i}.o", objs[i]) for i in range(3)]
    make_manifest(lib, entries)
    thin = make_thin(lib, name, [p for p, _ in entries])
    seed_good_artifact(name)
    # Keep magic + only 16 bytes of the first 60-byte header -> truncated.
    data = thin.read_bytes()
    thin.write_bytes(data[:24])
    print(f"  truncated {thin} from {len(data)} to 24 bytes")


def build_ordermismatch() -> None:
    name = "ordermismatch"
    lib = LIBS / name
    objs = []
    for i in range(3):
        objs.append(_small_object(lib, f"objects/o{i}.o", f"order_o{i}", i + 10))
    manifest_order = [f"objects/o{i}.o" for i in range(3)]
    entries = [(p, lib / p) for p in manifest_order]
    make_manifest(lib, entries)
    make_thin(lib, name, manifest_order)
    seed_good_artifact(name)
    # Rebuild the thin archive in a different physical order; manifest stays.
    thin = lib / "archive" / f"lib{name}.a"
    thin.unlink()
    run([AR, "--thin", "rcs", str(thin.relative_to(lib)),
         "objects/o2.o", "objects/o0.o", "objects/o1.o"], cwd=lib)
    print(f"  rebuilt {thin} with order [o2,o0,o1] vs manifest [o0,o1,o2]")


def build_missingobject() -> None:
    name = "missingobject"
    lib = LIBS / name
    o0 = _small_object(lib, "objects/keep.o", "missing_keep", 1)
    gone = _small_object(lib, "objects/gone.o", "missing_gone", 9)
    entries = [("objects/keep.o", o0), ("objects/gone.o", gone)]
    make_manifest(lib, entries)
    make_thin(lib, name, [p for p, _ in entries])
    seed_good_artifact(name)
    # CI/archive reference the object but it is absent on the volume now.
    (lib / "objects" / "gone.o").unlink()
    print("  removed objects/gone.o after seeding")


def _last_object_variants(lib: Path) -> tuple[Path, Path]:
    """Build original and same-length swapped last.o variants via assembly."""
    orig_s = lib / "src" / "last_orig.s"
    swap_s = lib / "src" / "last_swap.s"
    orig_o = lib / "objects" / "last.orig.o"
    swap_o = lib / "objects" / "last.swap.o"
    orig_s.parent.mkdir(parents=True, exist_ok=True)
    orig_o.parent.mkdir(parents=True, exist_ok=True)
    pattern = ",".join(f"0x{(i * 7 + 0x10) & 0xff:02x}" for i in range(64))
    base = (
        '.section .rodata\n'
        '.globl last_payload\n'
        '.type last_payload,@object\n'
        'last_payload:\n'
        f'    .byte {pattern}\n'
        '.size last_payload, 64\n'
        '.text\n'
        '.globl last_value\n'
        '.type last_value,@function\n'
        'last_value:\n'
        '    mov $42,%eax\n'
        '    ret\n'
        '.size last_value, .-last_value\n'
        '.section .note.GNU-stack,"",@progbits\n'
    )
    swapped = base.replace("0x10", "0xee", 1)  # flip the first payload byte only
    orig_s.write_text(base, encoding="utf-8")
    swap_s.write_text(swapped, encoding="utf-8")
    run([AS, str(orig_s.relative_to(lib)), "-o", str(orig_o.relative_to(lib))], cwd=lib)
    run([AS, str(swap_s.relative_to(lib)), "-o", str(swap_o.relative_to(lib))], cwd=lib)
    assert orig_o.stat().st_size == swap_o.stat().st_size, "swap variants must be equal length"
    return orig_o, swap_o


def build_swaplast() -> None:
    name = "swaplast"
    lib = LIBS / name
    p0 = _small_object(lib, "objects/p0.o", "swap_p0", 1)
    p1 = _small_object(lib, "objects/p1.o", "swap_p1", 2)
    orig_last, swap_last = _last_object_variants(lib)
    last_live = lib / "objects" / "last.o"
    shutil.copyfile(orig_last, last_live)
    entries = [("objects/p0.o", p0), ("objects/p1.o", p1), ("objects/last.o", last_live)]
    make_manifest(lib, entries)  # records ORIGINAL last SHA
    make_thin(lib, name, [p for p, _ in entries])
    seed_good_artifact(name)
    # Same-length content replacement of the LAST object after CI manifest.
    shutil.copyfile(swap_last, last_live)
    assert last_live.stat().st_size == orig_last.stat().st_size
    assert sha256_file(last_live) != sha256_file(orig_last)
    print(f"  replaced objects/last.o with same-length variant "
          f"({last_live.stat().st_size} bytes, sha changed)")


def main() -> int:
    for tool in (CC, AS, AR):
        if shutil.which(tool) is None:
            raise SystemExit(f"required tool not found on PATH: {tool}")

    print(f"[make_samples] root={ROOT}")
    if VOL.exists():
        shutil.rmtree(VOL)
    if ART.exists():
        shutil.rmtree(ART)
    LIBS.mkdir(parents=True)
    ART.mkdir(parents=True)

    total_big = build_sample128()
    build_dupnames()
    build_badmagic()
    build_truncated()
    build_ordermismatch()
    build_missingobject()
    build_swaplast()

    print("\n[make_samples] generated libraries:")
    for d in sorted(LIBS.iterdir()):
        if d.is_dir():
            thin = list((d / "archive").glob("*.a")) if (d / "archive").is_dir() else []
            manifest = d / "ci" / "manifest.json"
            print(f"  - {d.name:16s} thin={thin[0].name if thin else '-':20s} "
                  f"manifest={'yes' if manifest.is_file() else 'NO'}")
    print(f"\n[make_samples] sample128 object total: {total_big} bytes "
          f"({total_big / 1048576:.3f} MiB)")
    print(f"[make_samples] seeded last-good artifacts under {ART}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
