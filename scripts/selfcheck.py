#!/usr/bin/env python3
"""End-to-end API self-check for the GST conversion service.

Runs against an already-started uvicorn instance:
  * health / library listing;
  * converts sample128 while an external watchdog samples the artifacts tree
    and measures the peak total bytes of files newly created by the run
    (independent of the engine's own accounting);
  * downloads every produced artifact and verifies SHA-256;
  * converts dupnames for the GNU ld harness;
  * exercises all five required failure reasons and asserts the previously
    seeded last-good artifact stays downloadable;
  * unknown-library / missing-artifact 404 paths;
  * a second sample128 conversion and the metrics log.

Writes a JSON summary (including all measured numbers) and exits non-zero on
any failed assertion.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

LIMIT_144 = 144 * 1024 * 1024
EXPECTED_LIBS = ["sample128", "dupnames", "badmagic", "truncated",
                 "ordermismatch", "missingobject", "swaplast"]
FAILURE_CASES = {
    "badmagic": "ARCHIVE_MAGIC_INVALID",
    "truncated": "ARCHIVE_TRUNCATED",
    "ordermismatch": "MANIFEST_MISMATCH",
    "missingobject": "OBJECT_MISSING",
    "swaplast": "DIGEST_MISMATCH",
}


class Watchdog(threading.Thread):
    """Poll <artifacts> and sum sizes of paths absent at baseline."""

    def __init__(self, root: Path, interval: float = 0.005):
        super().__init__(daemon=True)
        self.root = root
        self.interval = interval
        self._stop_event = threading.Event()
        self.baseline: dict[str, int] = {}
        self.peak = 0
        self.peak_sample: dict[str, int] = {}
        self.samples = 0

    def snapshot(self) -> dict[str, int]:
        out: dict[str, int] = {}
        if not self.root.exists():
            return out
        for dirpath, _dirnames, filenames in os.walk(self.root):
            for fn in filenames:
                p = Path(dirpath) / fn
                try:
                    out[str(p.relative_to(self.root))] = p.stat().st_size
                except OSError:
                    pass
        return out

    def run(self) -> None:
        self.baseline = self.snapshot()
        while not self._stop_event.is_set():
            cur = self.snapshot()
            new_total = 0
            new_files: dict[str, int] = {}
            for rel, size in cur.items():
                if rel not in self.baseline:
                    new_total += size
                    new_files[rel] = size
            self.samples += 1
            if new_total > self.peak:
                self.peak = new_total
                self.peak_sample = new_files
            self._stop_event.wait(self.interval)

    def request_stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=10)


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def request(self, method: str, path: str, expect_json: bool = True):
        url = self.base + path
        req = urllib.request.Request(url, method=method)
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                body = resp.read()
                status = resp.status
                headers = dict(resp.headers)
        except urllib.error.HTTPError as exc:
            body = exc.read()
            status = exc.code
            headers = dict(exc.headers)
        try:
            parsed = json.loads(body.decode("utf-8")) if body else None
        except (json.JSONDecodeError, UnicodeDecodeError):
            # Binary artifact downloads are not JSON.
            parsed = None
        return status, parsed, body, headers

    def get_json(self, path: str):
        return self.request("GET", path)[0:2]

    def post_json(self, path: str):
        return self.request("POST", path)

    def download(self, path: str, dest: Path) -> Path:
        status, _j, body, _h = self.request("GET", path)
        if status != 200:
            raise AssertionError(f"download {path} failed status={status}: {body[:200]!r}")
        dest.write_bytes(body)
        return dest


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--artifacts", required=True)
    ap.add_argument("--download-dir", required=True)
    ap.add_argument("--summary-out", required=True)
    args = ap.parse_args()

    art = Path(args.artifacts)
    dl = Path(args.download_dir)
    dl.mkdir(parents=True, exist_ok=True)
    c = Client(args.base_url)
    results: list[dict] = []
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append({"check": name, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}")
        if not ok:
            failures.append(name)

    # Wait for health (server may still be starting).
    health = None
    for _ in range(120):
        try:
            st, j = c.get_json("/api/health")
            if st == 200 and j and j.get("status") == "ok":
                health = j
                break
        except Exception:
            pass
        time.sleep(0.5)
    check("health", health is not None, json.dumps(health, ensure_ascii=False) if health else "server not reachable")
    if not health:
        return _finish(args, results, failures, None)

    st, libs_doc = c.get_json("/api/libraries")
    names = sorted(l.get("name") for l in (libs_doc or {}).get("libraries", []))
    check("library listing contains all 7 samples",
          st == 200 and all(n in names for n in EXPECTED_LIBS), f"names={names}")

    # ---- sample128 with external peak watchdog -----------------------------
    wd = Watchdog(art)
    wd.start()
    t0 = time.perf_counter()
    st, rep, _body, _h = c.post_json("/api/libraries/sample128/convert")
    elapsed = time.perf_counter() - t0
    wd.request_stop()

    if st != 200 or not rep or not rep.get("ok"):
        check("sample128 convert", False, f"status={st} body={str(rep)[:500]}")
        return _finish(args, results, failures, None)
    rm = rep["read_metrics"]; dm = rep["disk_metrics"]; budget = rep["budget"]
    check("sample128 member_count=16", rep["member_count"] == 16, f"members={rep['member_count']}")
    check("sample128 logical object bytes >= 128 MiB",
          rm["object_bytes_logical"] >= 128 * 1024 * 1024,
          f"logical={rm['object_bytes_logical']} ({rm['object_bytes_logical']/1048576:.3f} MiB)")
    check("sample128 metered object bytes read > 0 and >= logical",
          rm["object_bytes_read"] >= rm["object_bytes_logical"],
          f"read={rm['object_bytes_read']} ({rm['object_bytes_read']/1048576:.3f} MiB) "
          f"calls={rm['object_read_calls']}")
    check("engine peak new-file bytes <= 144 MiB",
          budget["within_limit"] and dm["peak_new_file_bytes"] <= LIMIT_144,
          f"peak={dm['peak_new_file_bytes']} ({dm['peak_new_file_mib']} MiB)")
    check("external watchdog peak new bytes <= 144 MiB",
          wd.peak <= LIMIT_144,
          f"watchdog_peak={wd.peak} ({wd.peak/1048576:.3f} MiB) samples={wd.samples} "
          f"peak_files={json.dumps(wd.peak_sample, ensure_ascii=False)[:300]}")

    s128 = c.download("/api/libraries/sample128/artifact", dl / "sample128.a")
    got_sha = sha256_file(s128)
    check("sample128 download sha256 matches report", got_sha == rep["archive"]["sha256"],
          f"size={s128.stat().st_size} sha={got_sha[:16]}")
    check("sample128 download size matches report", s128.stat().st_size == rep["archive"]["size"],
          f"file={s128.stat().st_size} report={rep['archive']['size']}")

    # ---- dupnames ----------------------------------------------------------
    st, dup, _b, _h = c.post_json("/api/libraries/dupnames/convert")
    check("dupnames convert ok with 2 members", st == 200 and dup and dup.get("ok") and dup["member_count"] == 2,
          f"status={st}")
    dup_a = c.download("/api/libraries/dupnames/artifact", dl / "dupnames.a")
    check("dupnames download sha256 matches", sha256_file(dup_a) == dup["archive"]["sha256"],
          f"size={dup_a.stat().st_size}")
    dup_names = [m["ar_name"] for m in dup["members"]]
    check("dupnames both ar_name=foo.o in order", dup_names == ["foo.o", "foo.o"], f"names={dup_names}")
    check("dupnames source paths are distinct dirs",
          [m["source_path"] for m in dup["members"]] ==
          ["objects/dirA/foo.o", "objects/dirB/foo.o"],
          str([m["source_path"] for m in dup["members"]]))
    # Competing symbol order in the generated armap.
    who_entries = [m for m in dup["members"] if "who" in m["symbols"]]
    check("dupnames both members define who with A first",
          [m["source_path"] for m in who_entries] ==
          ["objects/dirA/foo.o", "objects/dirB/foo.o"],
          str([(m["source_path"], m["symbols"]) for m in dup["members"]]))

    # ---- failure cases + last-good download --------------------------------
    for name, expected_code in FAILURE_CASES.items():
        st, body, _raw, _h = c.post_json(f"/api/libraries/{name}/convert")
        err = (body or {}).get("error") or {}
        code = err.get("code")
        check(f"{name} fails with {expected_code}",
              st == 422 and code == expected_code,
              f"status={st} code={code} message={err.get('message','')[:120]}")
        prev = (body or {}).get("previous_artifact") or {}
        check(f"{name} failure response points at previous artifact",
              prev.get("available") is True and prev.get("download_url") == f"/api/libraries/{name}/artifact",
              json.dumps(prev, ensure_ascii=False)[:200])
        lg = c.download(f"/api/libraries/{name}/artifact", dl / f"{name}.lastgood.a")
        lg_sha = sha256_file(lg)
        check(f"{name} last-good artifact downloads and matches seeded sha",
              bool(prev.get("sha256")) and lg_sha == prev["sha256"],
              f"size={lg.stat().st_size} sha={lg_sha[:16]} prev_sha={str(prev.get('sha256'))[:16]}")
        st2, state = c.get_json(f"/api/libraries/{name}")
        lf = (state or {}).get("state", {}).get("last_failure") or {}
        ls = (state or {}).get("state", {}).get("last_success") or {}
        check(f"{name} state records failure code and retains last_success",
              lf.get("code") == expected_code and bool(ls.get("archive_sha256")),
              f"last_failure={lf.get('code')} last_success={bool(ls)}")

    # ---- 404 paths ----------------------------------------------------------
    st, body = c.get_json("/api/libraries/does-not-exist") if False else (None, None)
    status, parsed, _b, _h = c.request("POST", "/api/libraries/nope/convert")
    check("unknown library convert -> 404 LIBRARY_NOT_FOUND",
          status == 404 and (parsed or {}).get("error", {}).get("code") == "LIBRARY_NOT_FOUND",
          f"status={status} body={str(parsed)[:200]}")
    status, parsed, _b, _h = c.request("GET", "/api/libraries/nope/artifact")
    check("missing artifact download -> 404 ARTIFACT_NOT_FOUND",
          status == 404 and (parsed or {}).get("error", {}).get("code") == "ARTIFACT_NOT_FOUND",
          f"status={status} body={str(parsed)[:200]}")

    # ---- second sample128 conversion (re-conversion / atomic replace) -----
    st, rep2, _b, _h = c.post_json("/api/libraries/sample128/convert")
    check("sample128 second conversion succeeds", st == 200 and rep2 and rep2.get("ok"), f"status={st}")
    s128b = c.download("/api/libraries/sample128/artifact", dl / "sample128.run2.a")
    check("sample128 re-download after replace matches run2 sha",
          sha256_file(s128b) == rep2["archive"]["sha256"], "atomic publish stable")

    st, metrics = c.get_json("/api/metrics?limit=100")
    recs = (metrics or {}).get("records", [])
    s128_recs = [r for r in recs if r.get("name") == "sample128" and r.get("ok")]
    check("metrics log records every sample128 conversion with read bytes",
          st == 200 and len(s128_recs) >= 2 and all(r.get("object_bytes_read", 0) > 0 for r in s128_recs),
          f"sample128 ok records={len(s128_recs)} reads={[r.get('object_bytes_read') for r in s128_recs]}")
    fail_recs = [r for r in recs if r.get("name") in FAILURE_CASES and not r.get("ok")]
    check("metrics log records all five failure attempts",
          len({r.get('name') for r in fail_recs}) == 5,
          f"failed libs={sorted({r.get('name') for r in fail_recs})}")

    summary = {
        "base_url": args.base_url,
        "elapsed_first_sample128_seconds": round(elapsed, 3),
        "sample128": {
            "report": rep,
            "watchdog_peak_new_file_bytes": wd.peak,
            "watchdog_peak_new_file_mib": round(wd.peak / 1048576, 3),
            "downloaded_sha256": got_sha,
        },
        "dupnames_report": {
            "archive_sha256": dup["archive"]["sha256"],
            "archive_size": dup["archive"]["size"],
            "read_metrics": dup["read_metrics"],
            "disk_metrics": dup["disk_metrics"],
        },
        "checks": results,
        "failures": failures,
    }
    Path(args.summary_out).write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return _finish(args, results, failures, summary)


def _finish(args, results, failures, summary) -> int:
    print(f"\n==== selfcheck: {len(results) - len(failures)}/{len(results)} checks passed ====")
    if summary is not None:
        print(f"summary written to {args.summary_out}")
    if failures:
        print("FAILED CHECKS:", failures)
        return 1
    print("ALL API SELF-CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
