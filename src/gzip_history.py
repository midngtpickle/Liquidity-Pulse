"""
Liquidity-Pulse - Append-safe gzipped JSONL history

The recorders keep their history as gzipped JSONL, one file per UTC day. This module is
the one place that knows how to write those files so that an unclean stop cannot damage
them, and how to recover the ones that were damaged before it existed.

Why the old depth files broke
-----------------------------
The depth recorder used to hold one `gzip.open(path, "at")` stream open all day and
`flush()` it every 60 records. A gzip flush is a zlib *sync* flush: it pushes the bytes
out but does not finish the stream. When the process was killed (shutdown, sign-out,
Task Scheduler stopping it) the member was left without its end-of-stream marker. The
next start appended a fresh member after it, and every ordinary gzip reader then tries
to decode that new member's header as a continuation of the unfinished deflate stream
and fails with "invalid block type" -- making the *whole day* look unreadable, even
though almost all of it is intact.

The fix
-------
Write every batch as its own complete gzip member, in a single `write()` of
already-compressed bytes. A kill can then lose at most the batch still in memory, and the
file on disk is always a run of complete members, which every gzip reader accepts. The
one remaining hazard -- a kill landing in the middle of that single write, e.g. a power
cut -- leaves one torn member at the tail, which `repair_file` fixes on the next start.

Salvage
-------
`salvage_lines` walks the raw bytes member by member. A member that decodes to its end
is taken whole. A member that breaks is decoded as far as it goes, and the scan resumes
at the next gzip header after it. Lines that are not valid JSON objects (the torn last
line of a broken member, or noise) are dropped; exact duplicate lines are dropped once.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import shutil
import time
import zlib
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger("GzipHistory")

GZIP_MAGIC = b"\x1f\x8b\x08"
_CHUNK = 4096
_FINE = 64


# ----------------------------------------------------------------- writing

def append_lines(path: Path, lines: List[str]) -> None:
    """
    Append `lines` (each without a trailing newline) to `path` as one complete gzip
    member, in a single write. Safe to call on a file that does not exist yet.
    """
    if not lines:
        return
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    member = gzip.compress(payload, compresslevel=6)
    with open(path, "ab") as f:
        f.write(member)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass


# ----------------------------------------------------------------- reading

def is_clean(path: Path) -> bool:
    """True if an ordinary gzip reader can read the whole file without error."""
    try:
        with gzip.open(path, "rb") as f:
            while f.read(1 << 20):
                pass
        return True
    except (OSError, EOFError, zlib.error):
        return False


def _decode_member(data: bytes, start: int) -> Tuple[bytes, Optional[int]]:
    """
    Decode the gzip member starting at `start` as far as it goes.

    Returns (decoded bytes, end offset). End offset is None when the member did not
    finish cleanly (torn, or followed by bytes zlib rejects).

    Input is fed in 4KB chunks. When zlib rejects a chunk, that chunk is replayed from a
    saved decoder state in ever smaller pieces, down to single bytes, so everything up
    to the exact point of failure is kept. That matters: the bytes zlib rejects are
    usually the *next* member's header, and the same chunk holds this member's last
    lines.
    """
    d = zlib.decompressobj(31)
    out: List[bytes] = []
    pos = start
    n = len(data)
    sizes = (_CHUNK, _FINE, 1)
    level = 0
    while pos < n:
        size = sizes[level]
        piece = data[pos:pos + size]
        saved = d.copy()
        try:
            out.append(d.decompress(piece))
        except zlib.error:
            if level == len(sizes) - 1:
                break                       # this exact byte is where the stream breaks
            d = saved
            level += 1                      # replay the same span in smaller pieces
            continue
        if d.eof:
            return b"".join(out), pos + len(piece) - len(d.unused_data)
        pos += len(piece)
    try:
        out.append(d.flush())
    except zlib.error:
        pass
    return b"".join(out), None


def salvage_lines(path: Path) -> Tuple[List[bytes], Dict[str, int]]:
    """
    Recover every valid JSON line from a possibly damaged gzipped JSONL file, in file
    order. Returns (lines, stats).
    """
    data = Path(path).read_bytes()
    stats = {"members": 0, "broken_members": 0, "lines": 0, "dropped": 0, "duplicates": 0}
    seen = set()
    lines: List[bytes] = []

    pos = 0
    while True:
        start = data.find(GZIP_MAGIC, pos)
        if start < 0:
            break
        decoded, end = _decode_member(data, start)
        stats["members"] += 1
        if end is None:
            stats["broken_members"] += 1
            pos = start + 1
        else:
            pos = end

        for raw in decoded.split(b"\n"):
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                stats["dropped"] += 1
                continue
            if not isinstance(obj, dict) or "t" not in obj:
                stats["dropped"] += 1
                continue
            if raw in seen:
                stats["duplicates"] += 1
                continue
            seen.add(raw)
            lines.append(raw)

    stats["lines"] = len(lines)
    return lines, stats


def iter_records(path: Path) -> Iterator[dict]:
    """Every record in a history file, damaged or not. Fast path when the file is clean."""
    path = Path(path)
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            records = []
            for line in f:
                try:
                    records.append(json.loads(line))
                except ValueError:
                    continue
        yield from records
        return
    except (OSError, EOFError, zlib.error):
        pass
    lines, _ = salvage_lines(path)
    for raw in lines:
        yield json.loads(raw)


# ------------------------------------------------------------------ repair

def repair_file(path: Path, damaged_dir: Optional[Path] = None,
                apply: bool = True) -> Dict[str, object]:
    """
    Rewrite a damaged history file as one clean gzip member holding every line that
    could be salvaged. The original is never deleted: it is moved into `damaged_dir`
    (default: `<dir>/_damaged/`) so the repair can always be undone by hand.

    Returns a dict describing what happened. With apply=False nothing is written.
    """
    path = Path(path)
    result: Dict[str, object] = {"file": path.name}
    if is_clean(path):
        result["status"] = "clean"
        return result

    lines, stats = salvage_lines(path)
    result.update(stats)
    result["bytes_before"] = path.stat().st_size

    if not apply:
        result["status"] = "damaged (dry run)"
        return result

    damaged_dir = Path(damaged_dir) if damaged_dir else path.parent / "_damaged"
    damaged_dir.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".repairing")
    with gzip.open(tmp, "wb", compresslevel=6) as f:
        for raw in lines:
            f.write(raw + b"\n")

    # Verify before touching the original.
    if not is_clean(tmp):
        tmp.unlink(missing_ok=True)
        result["status"] = "repair failed verification; original left in place"
        return result
    with gzip.open(tmp, "rb") as f:
        written = sum(1 for _ in f)
    if written != len(lines):
        tmp.unlink(missing_ok=True)
        result["status"] = "repair line count mismatch; original left in place"
        return result

    backup = damaged_dir / path.name
    if backup.exists():
        backup = damaged_dir / f"{path.stem}.{int(time.time())}{path.suffix}"
    shutil.move(str(path), str(backup))
    os.replace(tmp, path)

    result["status"] = "repaired"
    result["bytes_after"] = path.stat().st_size
    result["original_moved_to"] = str(backup)
    logger.info(f"Repaired {path.name}: {len(lines)} lines kept, "
                f"{stats['broken_members']} broken member(s); original in {backup}")
    return result
