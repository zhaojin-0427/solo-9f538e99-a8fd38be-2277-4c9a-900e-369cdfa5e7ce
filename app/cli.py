"""Command-line entry point for one-off conversions and sample seeding.

Examples:
    python -m app.cli list --volume /workspace/build-volume
    python -m app.cli convert --lib-dir /workspace/build-volume/libraries/dupnames \
        --artifacts /workspace/artifacts --name dupnames
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .converter import convert_library
from .errors import ConversionError
from .state import load_state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="GST thin->regular archive converter CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="list libraries under a build volume")
    p_list.add_argument("--volume", default="build-volume")

    p_conv = sub.add_parser("convert", help="convert one library directory")
    p_conv.add_argument("--lib-dir", required=True)
    p_conv.add_argument("--artifacts", default="artifacts")
    p_conv.add_argument("--name", required=True)

    args = parser.parse_args(argv)

    if args.cmd == "list":
        root = Path(args.volume) / "libraries"
        if not root.is_dir():
            print(f"no libraries dir: {root}", file=sys.stderr)
            return 2
        for d in sorted(p for p in root.iterdir() if p.is_dir()):
            state = load_state(Path(args.artifacts) if args.artifacts else Path("artifacts"), d.name)
            print(d.name, "last_success=", bool(state.get("last_success")),
                  "last_failure=", (state.get("last_failure") or {}).get("code"))
        return 0

    try:
        report = convert_library(
            lib_dir=Path(args.lib_dir),
            artifacts_root=Path(args.artifacts),
            name=args.name,
        )
    except ConversionError as exc:
        print(json.dumps({"ok": False, "error": exc.to_dict()}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
