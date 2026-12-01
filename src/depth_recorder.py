"""
Liquidity-Pulse - Order Book Depth Recorder

Appends a continuous history of order book state to gzipped JSONL, one file per UTC day.
Each batch is written as its own complete gzip member (src/gzip_history.py), so an
unclean stop loses at most the last few seconds and never damages the file.

Exchanges do not serve historical order books, so the imbalance signal cannot be
backtested from data you can fetch later. It can only be tested against data you started
recording beforehand. This module exists so that recording starts now rather than after
the question becomes urgent.

Tiers written:

  liq      - every liquidation from the venues in liquidation_feed.py, unthrottled.
             Sparse and individually meaningful, and a cascade is exactly the burst
             sampling would discard. Same file as the depth records on purpose: the
             question worth asking about a cascade is what the book did around it,
             and one file sorted by `t` is already aligned.
  depth    - derived band metrics, once per second. Small, and the series analysis
             actually runs over. ~13MB/day raw, 2-3MB gzipped.
  book     - top-N levels per side, once per minute. Insurance: derived-only logging
             locks you into the band widths and features you thought of on day one, and
             a book snapshot lets any of them be recomputed later. ~6MB/day.
  gap      - an explicit marker whenever continuity breaks.

Gap markers matter more than they look. A recorder that silently stitches across a
reconnect produces a series that appears continuous and is not, and nothing downstream
can tell. Every reseed, reconnect, start and stop is recorded.
"""

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Any, Set

import gzip_history

logger = logging.getLogger("DepthRecorder")


class DepthRecorder:
    # Wider than the dashboard's three bands. Recording is cheap; regret is not.
    BANDS: List[float] = [0.001, 0.0025, 0.005, 0.01, 0.02]
    # A book snapshot is ~25KB of JSON; never let a burst grow the buffer without bound.
    MAX_BUFFER_BYTES: int = 512 * 1024

    def __init__(
        self,
        directory: Path,
        derived_interval: float = 1.0,
        snapshot_interval: float = 60.0,
        snapshot_levels: int = 500,
        flush_interval: float = 10.0
    ):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.derived_interval = derived_interval
        self.snapshot_interval = snapshot_interval
        self.snapshot_levels = snapshot_levels
        self.flush_interval = flush_interval

        # Refuse to be the second writer. Two processes appending to one gzip file
        # produce an unreadable file, not a merged one -- see src/runlock.py for the
        # incident this exists because of.
        from runlock import RunLock
        self._lock = RunLock(self.directory / ".recorder.lock", "depth recorder").acquire()

        self._buffer: List[str] = []
        self._buffer_bytes: int = 0
        self._buffer_date: Optional[str] = None
        self._last_flush: float = time.time()
        self._prepared: Set[str] = set()
        self._last_derived: float = 0.0
        self._last_snapshot: float = 0.0
        self._records_written: int = 0

    # ------------------------------------------------------------------ files
    #
    # Records are buffered in memory and written out as one *complete* gzip member per
    # batch (see src/gzip_history.py). The old design held one gzip stream open all day,
    # and every unclean stop left an unterminated member that made the whole day's file
    # unreadable to ordinary gzip readers. A kill now loses at most the batch in memory
    # -- `flush_interval` seconds of records -- and never damages what is on disk.

    @staticmethod
    def _date_key(now: float) -> str:
        return datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d")

    def _path_for(self, date_key: str) -> Path:
        return self.directory / f"depth_{date_key}.jsonl.gz"

    def _prepare_file(self, date_key: str) -> None:
        """
        First write to a day's file in this process. If an earlier run left it damaged
        (unclean stop under the old writer, or a write torn by a power cut), repair it
        before appending, so new members do not land behind a broken one.
        """
        path = self._path_for(date_key)
        if path.exists() and path.stat().st_size > 0:
            try:
                result = gzip_history.repair_file(path)
                if result.get("status") not in ("clean", "repaired"):
                    logger.error(f"{path.name}: {result.get('status')}")
            except Exception as err:
                logger.error(f"Could not check {path.name} before appending: {err}")
        logger.info(f"Recording depth history to {path}")

    def _flush_buffer(self) -> None:
        if not self._buffer or self._buffer_date is None:
            self._buffer = []
            return
        date_key = self._buffer_date
        if date_key not in self._prepared:
            self._prepare_file(date_key)
            self._prepared.add(date_key)
        try:
            gzip_history.append_lines(self._path_for(date_key), self._buffer)
        except Exception as err:
            logger.error(f"Depth history write failed ({len(self._buffer)} records lost): {err}")
        self._buffer = []
        self._buffer_bytes = 0
        self._last_flush = time.time()

    def _write(self, record: Dict[str, Any], now: float) -> None:
        date_key = self._date_key(now)
        # Rotate at the UTC day boundary: a batch never spans two files.
        if self._buffer_date is not None and date_key != self._buffer_date:
            self._flush_buffer()
        self._buffer_date = date_key

        line = json.dumps(record, separators=(",", ":"))
        self._buffer.append(line)
        self._buffer_bytes += len(line)
        self._records_written += 1

        if (now - self._last_flush >= self.flush_interval
                or self._buffer_bytes >= self.MAX_BUFFER_BYTES):
            self._flush_buffer()

    # ---------------------------------------------------------------- records

    def mark_gap(self, reason: str, detail: Optional[str] = None) -> None:
        """
        Records a break in continuity. Analysis must treat a gap as a boundary, not
        interpolate across it.
        """
        now = time.time()
        record = {"t": round(now, 3), "type": "gap", "reason": reason}
        if detail:
            record["detail"] = detail
        self._write(record, now)
        logger.info(f"Depth history gap marked: {reason}")

    def _band_metrics(self, book, mid_price: float) -> Dict[str, Dict[str, float]]:
        """Single pass per side across every band, as in ws_feed.calculate_depth_delta."""
        floors = [mid_price * (1.0 - b) for b in self.BANDS]
        ceilings = [mid_price * (1.0 + b) for b in self.BANDS]
        bid_totals = [0.0] * len(self.BANDS)
        ask_totals = [0.0] * len(self.BANDS)

        for price, qty in book.bids.items():
            notional = price * qty
            for i, floor in enumerate(floors):
                if price >= floor:
                    bid_totals[i] += notional

        for price, qty in book.asks.items():
            notional = price * qty
            for i, ceiling in enumerate(ceilings):
                if price <= ceiling:
                    ask_totals[i] += notional

        return {
            f"{band * 100:g}%": {"b": round(bid_totals[i], 2), "a": round(ask_totals[i], 2)}
            for i, band in enumerate(self.BANDS)
        }

    def _snapshot(self, book, limit: int) -> Dict[str, List[List[float]]]:
        bids = sorted(book.bids.items(), key=lambda kv: kv[0], reverse=True)[:limit]
        asks = sorted(book.asks.items(), key=lambda kv: kv[0])[:limit]
        return {
            "bids": [[round(p, 2), q] for p, q in bids],
            "asks": [[round(p, 2), q] for p, q in asks]
        }

    def record(self, book, now: Optional[float] = None) -> None:
        """
        Called on every applied diff event. Writes at most one derived record per
        `derived_interval` and one book snapshot per `snapshot_interval`.
        """
        if not book.synced or not book.bids or not book.asks:
            return

        now = now if now is not None else time.time()
        due_derived = now - self._last_derived >= self.derived_interval
        due_snapshot = now - self._last_snapshot >= self.snapshot_interval
        if not (due_derived or due_snapshot):
            return

        best_bid = max(book.bids)
        best_ask = min(book.asks)
        mid_price = (best_bid + best_ask) / 2.0

        if due_derived:
            self._last_derived = now
            self._write({
                "t": round(now, 3),
                "type": "depth",
                "mid": round(mid_price, 2),
                "spread": round(best_ask - best_bid, 2),
                "uid": book.last_update_id,
                "bands": self._band_metrics(book, mid_price),
                # The reach the book is complete to. Bands wider than this are floors,
                # not measurements, and analysis needs to know which is which.
                "span": {
                    "bid": round(book.complete_bid_span_pct, 3),
                    "ask": round(book.complete_ask_span_pct, 3)
                }
            }, now)

        if due_snapshot:
            self._last_snapshot = now
            record = {
                "t": round(now, 3),
                "type": "book",
                "mid": round(mid_price, 2),
                "uid": book.last_update_id
            }
            record.update(self._snapshot(book, self.snapshot_levels))
            self._write(record, now)

    def record_liquidation(self, event, now: Optional[float] = None) -> None:
        """
        Append one liquidation, unthrottled.

        No sampling interval, unlike the depth records: liquidations are sparse and
        individually meaningful, and a cascade is precisely the burst you would be
        throwing away by sampling it.

        Recorded into the same daily file as the depth stream, deliberately. The
        interesting question about a cascade is what the order book was doing around
        it, and answering that across two files means aligning two clocks; in one
        file, sorted by `t`, it is already aligned.
        """
        now = now if now is not None else time.time()
        self._write({
            "t": round(now, 3),
            "type": "liquidation",
            "venue": event.venue,
            "sym": event.symbol,
            # LONG or SHORT: the position closed out, normalised across venues that
            # disagree about what their own side field means. See liquidation_feed.py.
            "side": event.liquidated_side,
            "px": event.price,
            "qty": event.qty,
            "usd": round(event.usd, 2),
            "et": round(event.event_time, 3)
        }, now)

    def close(self) -> None:
        self.mark_gap("stop")
        self._flush_buffer()
        self._lock.release()
