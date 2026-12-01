"""
Tests for the append-safe history writer, the repair path, and the depth recorder's use
of them. Standard library only:

    python -m unittest discover -s tests
"""

import gzip
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import gzip_history  # noqa: E402
from depth_recorder import DepthRecorder  # noqa: E402


def _read_plain(path: Path):
    """An ordinary gzip read: what any downstream analysis will do."""
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def _old_style_unterminated(path: Path, records):
    """Reproduce what the old writer left behind on a kill: a sync-flushed, unfinished member."""
    c = zlib.compressobj(6, zlib.DEFLATED, 31)
    payload = "".join(json.dumps(r) + "\n" for r in records).encode()
    data = c.compress(payload) + c.flush(zlib.Z_SYNC_FLUSH)
    with open(path, "ab") as f:
        f.write(data)


class FakeBook:
    def __init__(self, mid=60000.0):
        self.synced = True
        self.bids = {mid - i: 1.0 for i in range(1, 50)}
        self.asks = {mid + i: 1.0 for i in range(1, 50)}
        self.last_update_id = 1
        self.complete_bid_span_pct = 0.1
        self.complete_ask_span_pct = 0.1


class GzipHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_append_members_read_plainly(self):
        p = self.dir / "x.jsonl.gz"
        for i in range(5):
            gzip_history.append_lines(p, [json.dumps({"t": i, "n": j}) for j in range(3)])
        self.assertEqual(len(_read_plain(p)), 15)
        self.assertTrue(gzip_history.is_clean(p))

    def test_old_style_damage_is_unreadable_then_repaired(self):
        p = self.dir / "depth_2026-01-01.jsonl.gz"
        _old_style_unterminated(p, [{"t": i, "type": "depth"} for i in range(100)])
        gzip_history.append_lines(p, [json.dumps({"t": 1000 + i, "type": "depth"}) for i in range(50)])
        self.assertFalse(gzip_history.is_clean(p))

        result = gzip_history.repair_file(p)
        self.assertEqual(result["status"], "repaired")
        records = _read_plain(p)
        self.assertEqual(len(records), 150)
        self.assertEqual([r["t"] for r in records][:3], [0, 1, 2])
        # The original is kept, not deleted.
        self.assertTrue((self.dir / "_damaged" / p.name).exists())

    def test_torn_tail_member_is_repaired(self):
        p = self.dir / "t.jsonl.gz"
        gzip_history.append_lines(p, [json.dumps({"t": i}) for i in range(20)])
        member = gzip.compress(("\n".join(json.dumps({"t": 100 + i}) for i in range(20)) + "\n").encode())
        with open(p, "ab") as f:
            f.write(member[: len(member) // 2])   # power cut mid-write
        self.assertFalse(gzip_history.is_clean(p))
        gzip_history.repair_file(p)
        records = _read_plain(p)
        self.assertGreaterEqual(len(records), 20)
        self.assertEqual(records[0]["t"], 0)

    def test_dry_run_writes_nothing(self):
        p = self.dir / "d.jsonl.gz"
        _old_style_unterminated(p, [{"t": 1}])
        gzip_history.append_lines(p, [json.dumps({"t": 2})])
        before = p.read_bytes()
        result = gzip_history.repair_file(p, apply=False)
        self.assertTrue(str(result["status"]).startswith("damaged"))
        self.assertEqual(p.read_bytes(), before)
        self.assertFalse((self.dir / "_damaged").exists())


class DepthRecorderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_records_flush_and_close_cleanly(self):
        rec = DepthRecorder(self.dir, derived_interval=0.0, snapshot_interval=1e9, flush_interval=0.0)
        rec.mark_gap("start")
        book = FakeBook()
        for _ in range(10):
            rec.record(book)
        rec.close()
        files = list(self.dir.glob("depth_*.jsonl.gz"))
        self.assertEqual(len(files), 1)
        types = [r["type"] for r in _read_plain(files[0])]
        self.assertEqual(types[0], "gap")
        self.assertEqual(types[-1], "gap")
        self.assertGreaterEqual(types.count("depth"), 1)

    def test_starting_on_a_damaged_day_repairs_it_first(self):
        day = time.strftime("%Y-%m-%d", time.gmtime())
        p = self.dir / f"depth_{day}.jsonl.gz"
        _old_style_unterminated(p, [{"t": i, "type": "depth"} for i in range(30)])
        rec = DepthRecorder(self.dir, flush_interval=0.0)
        rec.mark_gap("start")
        rec.close()
        records = _read_plain(p)
        self.assertEqual(len(records), 32)

    def test_hard_kill_leaves_a_readable_file(self):
        """Kill the recorder process without any cleanup; the file must still read plainly."""
        script = textwrap.dedent(f"""
            import sys, time, os
            sys.path.insert(0, {str(ROOT / 'src')!r})
            from depth_recorder import DepthRecorder
            sys.path.insert(0, {str(ROOT / 'tests')!r})
            from test_recorder_history import FakeBook
            rec = DepthRecorder({str(self.dir)!r}, derived_interval=0.0, flush_interval=0.05)
            rec.mark_gap("start")
            book = FakeBook()
            print("ready", flush=True)
            while True:
                rec.record(book)
                time.sleep(0.001)
        """)
        proc = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE)
        proc.stdout.readline()
        time.sleep(1.0)
        proc.kill()             # TerminateProcess on Windows: no finally, no atexit
        proc.wait()
        files = list(self.dir.glob("depth_*.jsonl.gz"))
        self.assertEqual(len(files), 1)
        self.assertGreater(len(_read_plain(files[0])), 10)


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        import recorder_health
        self.rh = recorder_health
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.saved = (dict(recorder_health.RECORDERS), recorder_health.STATE_PATH,
                      recorder_health.STATUS_PATH)
        self.depth_dir = base / "depth"
        self.depth_dir.mkdir()
        recorder_health.RECORDERS.clear()
        recorder_health.RECORDERS["depth"] = {"dir": self.depth_dir, "prefix": "depth_",
                                             "slot": 60, "type": "depth", "label": "Depth recorder"}
        recorder_health.STATE_PATH = base / "state.json"
        recorder_health.STATUS_PATH = base / "status.json"
        day = time.strftime("%Y-%m-%d", time.gmtime())
        self.file = self.depth_dir / f"depth_{day}.jsonl.gz"
        gzip_history.append_lines(self.file, [json.dumps({"t": time.time(), "type": "depth"})])

    def tearDown(self):
        rec, state, status = self.saved
        self.rh.RECORDERS.clear()
        self.rh.RECORDERS.update(rec)
        self.rh.STATE_PATH, self.rh.STATUS_PATH = state, status
        self.tmp.cleanup()

    def _dog(self):
        dog = self.rh.Watchdog(stale_minutes=15, grace_minutes=0, send=False)
        dog.said = []
        dog._say = dog.said.append
        dog.state["last_daily"] = "skip"     # keep the daily report out of these tests
        dog._daily_report = lambda now: None
        return dog

    def test_alerts_once_then_reports_recovery(self):
        dog = self._dog()
        dog.check()
        self.assertEqual(dog.said, [])

        old = time.time() - 40 * 60
        os.utime(self.file, (old, old))
        dog.check()
        dog.check()
        self.assertEqual(len(dog.said), 1)
        self.assertIn("stopped", dog.said[0])

        gzip_history.append_lines(self.file, [json.dumps({"t": time.time(), "type": "depth"})])
        dog.check()
        self.assertEqual(len(dog.said), 2)
        self.assertIn("writing again", dog.said[1])

    def test_resume_notice_after_downtime(self):
        old = time.time() - 3 * 3600
        os.utime(self.file, (old, old))
        dog = self._dog()                    # watchdog starts while the recorder is quiet
        gzip_history.append_lines(self.file, [json.dumps({"t": time.time(), "type": "depth"})])
        dog.check()
        self.assertEqual(len(dog.said), 1)
        self.assertIn("resumed", dog.said[0])


if __name__ == "__main__":
    unittest.main()
