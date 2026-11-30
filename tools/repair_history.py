"""
Liquidity-Pulse - Repair damaged recorder history files

Every depth file written before the append-safe writer (src/gzip_history.py) is likely
unreadable to ordinary gzip readers: each unclean stop left an unterminated gzip member,
and everything appended after it hides behind the break. The data is almost all still
there. This tool salvages every valid line and rewrites each damaged day as one clean
file.

Dry run by default -- it reports what it would do and writes nothing. With --apply,
each original is MOVED (never deleted) into `<history dir>/_damaged/` before the
repaired file takes its place, so any repair can be undone by moving the original back.

Do not run --apply against a directory while that recorder is writing to it: stop the
scheduled task first, or run it while the recorder is off. The recorder itself repairs
the current day's file on start, so leaving today alone is also fine.

    python tools/repair_history.py                      # dry run, both recorders
    python tools/repair_history.py --apply              # repair, both recorders
    python tools/repair_history.py --dir workspace/depth_history --apply
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import gzip_history  # noqa: E402

DEFAULT_DIRS = [ROOT / "workspace" / "depth_history",
                ROOT / "workspace" / "positioning_history"]


def main() -> int:
    parser = argparse.ArgumentParser(description="Repair damaged recorder history files")
    parser.add_argument("--dir", action="append", type=Path,
                        help="History directory to scan (repeatable). Default: both recorders.")
    parser.add_argument("--apply", action="store_true",
                        help="Actually rewrite damaged files (originals moved to _damaged/).")
    parser.add_argument("--include-corrupt", action="store_true",
                        help="Also attempt files already named *.CORRUPT.* (left alone by default).")
    args = parser.parse_args()

    dirs = args.dir or DEFAULT_DIRS
    totals = {"clean": 0, "damaged": 0, "repaired": 0, "failed": 0, "lines": 0}

    for directory in dirs:
        directory = directory if directory.is_absolute() else (Path.cwd() / directory)
        if not directory.exists():
            print(f"skip {directory} (missing)")
            continue
        print(f"\n== {directory}")
        for path in sorted(directory.glob("*.jsonl.gz")):
            if ".CORRUPT." in path.name and not args.include_corrupt:
                print(f"  {path.name:42} skipped (already marked CORRUPT)")
                continue
            result = gzip_history.repair_file(path, apply=args.apply)
            status = str(result["status"])
            if status == "clean":
                totals["clean"] += 1
                continue
            if status == "repaired":
                totals["repaired"] += 1
            elif status.startswith("damaged"):
                totals["damaged"] += 1
            else:
                totals["failed"] += 1
            totals["lines"] += int(result.get("lines", 0))
            print(f"  {path.name:42} {status:20} lines={result.get('lines')} "
                  f"broken_members={result.get('broken_members')} "
                  f"dropped={result.get('dropped')}")

    print(f"\nclean={totals['clean']} damaged={totals['damaged']} "
          f"repaired={totals['repaired']} failed={totals['failed']} "
          f"lines_salvaged={totals['lines']}")
    if totals["damaged"] and not args.apply:
        print("Dry run: nothing written. Re-run with --apply to repair "
              "(originals are moved to _damaged/, not deleted).")
    return 1 if totals["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
