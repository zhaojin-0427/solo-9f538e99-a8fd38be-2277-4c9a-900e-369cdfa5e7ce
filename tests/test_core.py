"""Core unit/integration tests for the converter.

Run from repo root:  python -m unittest discover -s tests -v
The toolchain tests are skipped if gcc/ar are unavailable.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.arreader import read_regular_archive  # noqa: E402
from app.converter import convert_library  # noqa: E402
from app.errors import ConversionError  # noqa: E402
from app.meter import MeteredReader, PeakByteTracker, ReadMeter  # noqa: E402

HAVE_TOOLCHAIN = shutil.which("gcc") and shutil.which("ar") and shutil.which("as")


class MeterTests(unittest.TestCase):
    def test_reader_counts_every_read_including_rereads(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "o.bin"
            p.write_bytes(b"0123456789" * 100)  # 1000 bytes
            meter = ReadMeter()
            with MeteredReader(p, meter, "o.bin", "test") as r:
                self.assertEqual(len(r.read(100)), 100)
                self.assertEqual(len(r.read(300)), 300)
                r.seek(0)
                self.assertEqual(len(r.read(1000)), 1000)  # full re-read
            self.assertEqual(meter.total_bytes, 1400)  # 100 + 300 + 1000
            self.assertEqual(meter.total_calls, 3)
            self.assertEqual(meter.members["o.bin"].phases["test"], 1400)

    def test_peak_tracker_counts_rename_once(self) -> None:
        t = PeakByteTracker()
        part = "/art/.tmp/x.part"
        final = "/art/x.a"
        t.add_written(part, 100)
        t.add_written(part, 50)
        self.assertEqual(t.peak_bytes, 150)
        t.rename(part, final)
        self.assertEqual(t.current_total(), 150)
        t.set_size("/art/x.json", 20)
        self.assertEqual(t.peak_bytes, 170)  # archive + sidecar coexist
        t.discard(final)
        self.assertEqual(t.current_total(), 20)


@unittest.skipUnless(HAVE_TOOLCHAIN, "gcc/ar/as required")
class ConversionIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gst-test-"))
        self.vol = self.tmp / "volume"
        self.art = self.tmp / "artifacts"
        self.vol.mkdir()
        self.art.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, cmd: list[str], cwd: Path) -> None:
        proc = subprocess.run(cmd, cwd=str(cwd), stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout)

    def _make_dup_library(self, root: Path) -> Path:
        """Build the two-same-basename sample library under root."""
        lib = root / "dup"
        (lib / "objects" / "dirA").mkdir(parents=True)
        (lib / "objects" / "dirB").mkdir(parents=True)
        (lib / "ci").mkdir()
        (lib / "archive").mkdir()
        (lib / "objects" / "dirA" / "foo.c").write_text(
            "int a_only(void){return 1;} int who(void){return 100;}\n")
        (lib / "objects" / "dirB" / "foo.c").write_text(
            "int b_only(void){return 2;} int who(void){return 200;}\n")
        self._run(["gcc", "-c", "-O0", "objects/dirA/foo.c", "-o", "objects/dirA/foo.o"], lib)
        self._run(["gcc", "-c", "-O0", "objects/dirB/foo.c", "-o", "objects/dirB/foo.o"], lib)
        entries = [
            {"path": "objects/dirA/foo.o",
             "sha256": hashlib.sha256((lib / "objects/dirA/foo.o").read_bytes()).hexdigest(),
             "size": (lib / "objects/dirA/foo.o").stat().st_size},
            {"path": "objects/dirB/foo.o",
             "sha256": hashlib.sha256((lib / "objects/dirB/foo.o").read_bytes()).hexdigest(),
             "size": (lib / "objects/dirB/foo.o").stat().st_size},
        ]
        (lib / "ci" / "manifest.json").write_text(
            json_dumps({"schema": "gst-ci-manifest/v1", "members": entries}), encoding="utf-8")
        self._run(["ar", "--thin", "rcs", "archive/libdup.a",
                   "objects/dirA/foo.o", "objects/dirB/foo.o"], lib)
        return lib

    def test_success_preserves_bytes_order_and_duplicate_names(self) -> None:
        lib = self._make_dup_library(self.vol)
        report = convert_library(lib_dir=lib, artifacts_root=self.art, name="dup")
        self.assertTrue(report["ok"])
        self.assertEqual(report["member_count"], 2)
        self.assertGreaterEqual(
            report["read_metrics"]["object_bytes_read"],
            report["read_metrics"]["object_bytes_logical"])
        self.assertLessEqual(report["disk_metrics"]["peak_new_file_bytes"], 144 * 1024 ** 2)

        out = self.art / "dup.a"
        self.assertTrue(out.is_file())
        members = read_regular_archive(out)
        self.assertEqual([m.name for m in members], ["foo.o", "foo.o"])
        # Byte-for-byte identity in order.
        with out.open("rb") as af:
            for m, src_rel in zip(members, ["objects/dirA/foo.o", "objects/dirB/foo.o"]):
                af.seek(m.data_offset)
                embedded = af.read(m.size)
                self.assertEqual(embedded, (lib / src_rel).read_bytes())
        # GNU ar recognizes the output and lists two foo.o.
        proc = subprocess.run(["ar", "t", str(out)], stdout=subprocess.PIPE, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), ["foo.o", "foo.o"])
        # Symbol map carries both competing who entries in order.
        meta = json_loads((self.art / "dup.members.json").read_text())
        self.assertEqual([m["source_path"] for m in meta["members"]],
                         ["objects/dirA/foo.o", "objects/dirB/foo.o"])
        self.assertIn("who", meta["members"][0]["symbols"])
        self.assertIn("who", meta["members"][1]["symbols"])

    def test_failures_report_codes_and_keep_last_good(self) -> None:
        good_lib = self._make_dup_library(self.vol)
        # Publish a known-good artifact under the resilient name.
        first = convert_library(lib_dir=good_lib, artifacts_root=self.art, name="resilient")
        good_sha = first["archive"]["sha256"]
        artifact = self.art / "resilient.a"
        self.assertTrue(artifact.is_file())

        def expect_code(mutate, code: str, lib_name: str = "resilient") -> None:
            lib = self.vol / f"lib_{code}"
            shutil.copytree(good_lib, lib)
            mutate(lib)
            with self.assertRaises(ConversionError) as ctx:
                convert_library(lib_dir=lib, artifacts_root=self.art, name=lib_name)
            self.assertEqual(ctx.exception.code, code, ctx.exception.message)

        # bad magic
        def m_magic(lib: Path) -> None:
            (lib / "archive" / "libdup.a").write_bytes(b"BAD-MAGIC-BYTES!!!")
        expect_code(m_magic, "ARCHIVE_MAGIC_INVALID")

        # truncation
        def m_trunc(lib: Path) -> None:
            t = lib / "archive" / "libdup.a"
            t.write_bytes(t.read_bytes()[:24])
        expect_code(m_trunc, "ARCHIVE_TRUNCATED")

        # manifest order mismatch: rebuild thin in reverse order.
        def m_order(lib: Path) -> None:
            t = lib / "archive" / "libdup.a"
            t.unlink()
            self._run(["ar", "--thin", "rcs", "archive/libdup.a",
                       "objects/dirB/foo.o", "objects/dirA/foo.o"], lib)
        expect_code(m_order, "MANIFEST_MISMATCH")

        # missing object
        def m_missing(lib: Path) -> None:
            (lib / "objects" / "dirA" / "foo.o").unlink()
        expect_code(m_missing, "OBJECT_MISSING")

        # same-length body swap of the last object -> digest mismatch
        def m_swap(lib: Path) -> None:
            p = lib / "objects" / "dirB" / "foo.o"
            b = bytearray(p.read_bytes())
            b[128] ^= 0xFF
            p.write_bytes(bytes(b))
        expect_code(m_swap, "DIGEST_MISMATCH")

        # The last published good artifact must survive all failures.
        self.assertTrue(artifact.is_file())
        self.assertEqual(hashlib.sha256(artifact.read_bytes()).hexdigest(), good_sha)
        state = json_loads((self.art / "resilient.state.json").read_text())
        self.assertEqual(state["last_success"]["archive_sha256"], good_sha)
        self.assertIn(state["last_failure"]["code"],
                      {"ARCHIVE_MAGIC_INVALID", "ARCHIVE_TRUNCATED", "MANIFEST_MISMATCH",
                       "OBJECT_MISSING", "DIGEST_MISMATCH"})


def json_dumps(obj) -> str:
    import json
    return json.dumps(obj)


def json_loads(text: str):
    import json
    return json.loads(text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
