"""
Liquidity-Pulse - Recorder health watchdog

The two recorders only matter if they keep running, and the failure mode is silent: a
sign-out, a sleep, a dropped connection, and the history simply has a hole in it that
nobody notices for weeks. This module makes the holes visible.

  * Silence alert   - a recorder whose files have not been written to for
                      `--stale-minutes` (default 15) gets one Telegram alert, and one
                      "recovered" message when it starts writing again.
  * Resume notice   - when the watchdog itself starts (normally at logon) and finds the
                      recorders had been off for a while, it says how long once they are
                      writing again, so overnight gaps are reported rather than discovered.
  * Daily coverage  - once per UTC day, how much of the previous UTC day each recorder
                      actually captured, with the 7-day average.

It also writes `workspace/recorder_health.json` on every check, for the dashboard or any
agent to read.

Telegram is sent only when TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set; otherwise
every message is logged instead (the dispatcher's dry-run behaviour).

What this cannot do: it runs on the same machine as the recorders, so when that machine
is off or signed out, the watchdog is off too. It reports those gaps after the fact.

    python src/recorder_health.py --once              # one check, print status
    python src/recorder_health.py --report --days 14  # coverage table
    python src/recorder_health.py --loop 300 --log workspace/logs/recorder_health.log
"""

import argparse
import json
import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).parent))

import gzip_history  # noqa: E402

logger = logging.getLogger("RecorderHealth")

ROOT = Path(__file__).resolve().parent.parent
WORKSPACE = ROOT / "workspace"
STATE_PATH = WORKSPACE / "recorder_health_state.json"
STATUS_PATH = WORKSPACE / "recorder_health.json"

# name -> (directory, file prefix, expected slot seconds, record type that counts)
RECORDERS: Dict[str, Dict[str, Any]] = {
    "depth": {"dir": WORKSPACE / "depth_history", "prefix": "depth_",
              "slot": 60, "type": "depth", "label": "Depth recorder"},
    "positioning": {"dir": WORKSPACE / "positioning_history", "prefix": "positioning_",
                    "slot": 300, "type": None, "label": "Positioning recorder"},
}


def _local(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().strftime("%a %d %b %H:%M")


def _duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours}h {minutes:02d}m"
    return f"{hours // 24}d {hours % 24}h"


def _day_files(cfg: Dict[str, Any]) -> List[Path]:
    return sorted(p for p in cfg["dir"].glob(f"{cfg['prefix']}*.jsonl.gz")
                  if ".CORRUPT." not in p.name)


def last_write(name: str) -> Optional[float]:
    """Most recent modification time across a recorder's day files."""
    files = _day_files(RECORDERS[name])
    if not files:
        return None
    return max(p.stat().st_mtime for p in files[-2:])


def day_coverage(name: str, day: str) -> Dict[str, Any]:
    """
    Fraction of a UTC day a recorder actually captured, measured as the share of its
    expected time slots (minutes for depth, 5-minute slots for positioning) holding at
    least one record. Reads damaged files too, via salvage.
    """
    cfg = RECORDERS[name]
    path = cfg["dir"] / f"{cfg['prefix']}{day}.jsonl.gz"
    slot = cfg["slot"]
    expected = 86400 // slot
    out: Dict[str, Any] = {"day": day, "coverage": 0.0, "slots": 0, "expected": expected}
    if not path.exists():
        return out
    slots = set()
    liquidations = 0
    gaps = 0
    for rec in gzip_history.iter_records(path):
        kind = rec.get("type")
        if kind == "liquidation":
            liquidations += 1
        elif kind == "gap":
            gaps += 1
        if cfg["type"] is not None and kind != cfg["type"]:
            continue
        t = rec.get("t")
        if isinstance(t, (int, float)):
            slots.add(int(t // slot))
    out["slots"] = len(slots)
    out["coverage"] = round(min(1.0, len(slots) / expected), 4)
    if name == "depth":
        out["liquidations"] = liquidations
        out["gaps"] = gaps
    return out


def coverage_table(days: int) -> List[Dict[str, Any]]:
    today = datetime.now(timezone.utc).date()
    rows = []
    for back in range(days, 0, -1):
        day = (today - timedelta(days=back)).isoformat()
        row: Dict[str, Any] = {"day": day}
        for name in RECORDERS:
            row[name] = day_coverage(name, day)
        rows.append(row)
    return rows


# ------------------------------------------------------------------- state

def _load_state() -> Dict[str, Any]:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(state: Dict[str, Any]) -> None:
    try:
        STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except Exception as err:
        logger.error(f"Could not save health state: {err}")


class Watchdog:
    def __init__(self, stale_minutes: float = 15.0, grace_minutes: float = 10.0,
                 resume_notice_minutes: float = 30.0, send: bool = True):
        self.stale = stale_minutes * 60
        self.grace = grace_minutes * 60
        self.resume_after = resume_notice_minutes * 60
        self.started = time.time()
        self.state = _load_state()
        self.state.setdefault("alerts", {})
        # How long each recorder had been quiet when the watchdog started. Normally
        # that is the time the machine was off or signed out.
        self.pending_resume: Dict[str, float] = {}
        for name in RECORDERS:
            lw = last_write(name)
            if lw is not None and self.started - lw > self.resume_after:
                self.pending_resume[name] = lw
        self.dispatcher = None
        if send:
            from telegram_bot import TelegramAlertDispatcher
            self.dispatcher = TelegramAlertDispatcher()
            if not self.dispatcher.is_configured():
                logger.warning("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set: "
                               "health messages will only be logged.")

    def _say(self, text: str) -> None:
        logger.info(text.replace("<b>", "").replace("</b>", ""))
        if self.dispatcher is not None:
            self.dispatcher.send_message(text, parse_mode="HTML")

    def check(self) -> Dict[str, Any]:
        now = time.time()
        in_grace = now - self.started < self.grace
        status: Dict[str, Any] = {"checked_at": round(now, 1), "recorders": {}}

        for name, cfg in RECORDERS.items():
            lw = last_write(name)
            age = None if lw is None else now - lw
            silent = age is None or age > self.stale
            status["recorders"][name] = {
                "last_write": lw, "age_seconds": None if age is None else round(age),
                "silent": silent,
            }
            alert = self.state["alerts"].get(name)

            if silent and not alert and not in_grace:
                since = lw or now
                self.state["alerts"][name] = {"since": since, "sent_at": now}
                self._say(f"🔴 <b>{cfg['label']} has stopped</b>\n"
                          f"Nothing written since {_local(since)} ({_duration(now - since)} ago).\n"
                          f"Check the \\Liquidity-Pulse\\ scheduled task and "
                          f"workspace/logs/.")
            elif not silent and alert:
                down = (lw or now) - alert["since"]
                del self.state["alerts"][name]
                self.pending_resume.pop(name, None)
                self._say(f"🟢 <b>{cfg['label']} is writing again</b>\n"
                          f"Gap of about {_duration(down)}, from {_local(alert['since'])}.")
            elif not silent and name in self.pending_resume and not in_grace:
                since = self.pending_resume.pop(name)
                self._say(f"🟡 <b>{cfg['label']} resumed</b>\n"
                          f"It was off for about {_duration(self.started - since)} "
                          f"({_local(since)} → {_local(self.started)}), "
                          f"most likely while the PC was off, asleep or signed out.")

        self._daily_report(now)
        _save_state(self.state)
        status["alerts"] = self.state["alerts"]
        try:
            STATUS_PATH.write_text(json.dumps(status, indent=2), encoding="utf-8")
        except Exception as err:
            logger.error(f"Could not write {STATUS_PATH.name}: {err}")
        return status

    def _daily_report(self, now: float) -> None:
        yesterday = (datetime.fromtimestamp(now, tz=timezone.utc).date()
                     - timedelta(days=1)).isoformat()
        if self.state.get("last_daily") == yesterday:
            return
        self.state["last_daily"] = yesterday
        rows = coverage_table(7)
        lines = [f"📊 <b>Recorder coverage, UTC {yesterday}</b>"]
        for name, cfg in RECORDERS.items():
            y = rows[-1][name]
            avg = sum(r[name]["coverage"] for r in rows) / len(rows)
            extra = ""
            if name == "depth":
                extra = f", {y.get('liquidations', 0)} liquidations, {y.get('gaps', 0)} gap markers"
            lines.append(f"{cfg['label']}: <b>{y['coverage']:.0%}</b> "
                         f"(7-day avg {avg:.0%}){extra}")
        lines.append("Below ~90% means the PC was off, asleep or signed out for part of the day.")
        self._say("\n".join(lines))


def _print_table(days: int) -> None:
    rows = coverage_table(days)
    print(f"{'UTC day':12} {'depth':>7} {'positioning':>12} {'liqs':>6} {'gaps':>5}")
    for r in rows:
        d, p = r["depth"], r["positioning"]
        print(f"{r['day']:12} {d['coverage']:>7.0%} {p['coverage']:>12.0%} "
              f"{d.get('liquidations', 0):>6} {d.get('gaps', 0):>5}")
    n = len(rows) or 1
    print(f"{'average':12} {sum(r['depth']['coverage'] for r in rows) / n:>7.0%} "
          f"{sum(r['positioning']['coverage'] for r in rows) / n:>12.0%}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Liquidity-Pulse recorder health watchdog")
    parser.add_argument("--once", action="store_true", help="Run one check and print status")
    parser.add_argument("--loop", type=float, default=0, help="Check every N seconds, forever")
    parser.add_argument("--report", action="store_true", help="Print a coverage table and exit")
    parser.add_argument("--days", type=int, default=14, help="Days in --report (default 14)")
    parser.add_argument("--stale-minutes", type=float, default=15.0)
    parser.add_argument("--no-telegram", action="store_true", help="Log messages only")
    parser.add_argument("--log", type=str, default=None, help="Log to this file (for pythonw)")
    args = parser.parse_args()

    handlers: List[logging.Handler] = []
    if args.log:
        Path(args.log).parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(args.log, encoding="utf-8"))
    elif sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    if args.report:
        _print_table(args.days)
        return

    if args.loop > 0:
        from runlock import RunLock, LockHeld
        try:
            RunLock(WORKSPACE / ".recorder_health.lock", "recorder health watchdog").acquire()
        except LockHeld as err:
            logger.error(str(err))
            raise SystemExit(1)
        dog = Watchdog(stale_minutes=args.stale_minutes, send=not args.no_telegram)
        logger.info(f"Watching recorders every {args.loop:.0f}s "
                    f"(silent after {args.stale_minutes:.0f} min).")
        while True:
            try:
                dog.check()
            except Exception as err:
                logger.exception(f"Health check failed: {err}")
            time.sleep(args.loop)

    # --once (default): no grace period, no messages unless something is wrong now.
    dog = Watchdog(stale_minutes=args.stale_minutes, grace_minutes=0,
                   send=not args.no_telegram)
    status = dog.check()
    if sys.stdout is not None:
        print(json.dumps(status, indent=2, default=str))


if __name__ == "__main__":
    main()
