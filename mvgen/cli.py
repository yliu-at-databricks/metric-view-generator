"""Command line entry point: ``mvgen`` or ``python -m mvgen``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional

from .generate import generate


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="mvgen",
        description="Generate Databricks metric view YAML files from specs that import "
        "shared dimension and measure definitions.",
    )
    ap.add_argument("--root", type=Path, required=True, help="directory holding the spec files")
    ap.add_argument(
        "--out",
        type=Path,
        required=True,
        help="output directory, or a .yaml file when exactly one spec is given",
    )
    ap.add_argument("specs", nargs="*", type=Path, help="only build these metric view specs")
    ap.add_argument(
        "--check",
        action="store_true",
        help="write nothing; exit 1 if any generated file is missing, different or stale",
    )
    ap.add_argument("--clean", action="store_true", help="delete stale generated files")
    ap.add_argument("-q", "--quiet", action="store_true")
    args = ap.parse_args(argv)

    if not args.root.is_dir():
        print(f"mvgen: root is not a directory: {args.root}", file=sys.stderr)
        return 2

    result = generate(args.root, args.out, specs=args.specs or None, check=args.check, clean=args.clean)

    for warning in result.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    for err in result.errors:
        print(f"error: {err}", file=sys.stderr)
    if result.errors:
        print(f"mvgen: {len(result.errors)} error(s); nothing written", file=sys.stderr)
        return 1

    say = (lambda *a: None) if args.quiet else print
    for p in result.written:
        say(f"wrote    {p}")
    for p in result.removed:
        say(f"removed  {p}")
    if not args.clean and not args.check:
        for p in result.stale:
            say(f"stale    {p} (run with --clean to delete)")
    if args.check:
        for p in result.out_of_date:
            print(f"out of date: {p}", file=sys.stderr)
        if result.out_of_date:
            print("mvgen: generated files are out of date; run mvgen and commit", file=sys.stderr)
            return 1
    say(
        f"mvgen: {len(result.written)} written, {len(result.unchanged)} unchanged, "
        f"{len(result.removed)} removed"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
