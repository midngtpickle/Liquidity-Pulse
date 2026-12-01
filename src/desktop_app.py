"""
Liquidity-Pulse - Desktop launcher

One click, no console windows. Run under pythonw.exe (the desktop shortcut does this):

  1. If the dashboard is already being served, just open another app window onto it.
  2. Otherwise start src/server.py hidden, with its output in workspace/logs/.
  3. Start the live feed (src/ws_feed.py) hidden -- unless the Record Depth scheduled
     task is already running one. That recorder writes the same depth_latest.json and
     liquidations_latest.json the dashboard reads, so a second feed would only double
     the websocket connections.
  4. Ask the server for a fresh telemetry build (the same pipeline the Refresh button
     runs), in the background so the window does not wait for it.
  5. Open the dashboard in an Edge (or Chrome) app window: no tabs, no address bar, its
     own taskbar entry. It uses a dedicated browser profile under workspace/, which is
     what lets this launcher see when the window is closed.
  6. When the window closes, stop what this launcher started. The scheduled recorders
     are not touched.

    pythonw src/desktop_app.py
    python  src/desktop_app.py --no-window    # serve only, for testing
"""

import argparse
import json
import logging
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import List, Optional

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
WORKSPACE = ROOT / "workspace"
LOG_DIR = WORKSPACE / "logs"
PROFILE_DIR = WORKSPACE / ".app_profile"

sys.path.insert(0, str(SRC))

logger = logging.getLogger("DesktopApp")

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

BROWSER_CANDIDATES = [
    Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
    Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
    Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
    Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
]


def _console_python() -> str:
    """
    python.exe next to whichever interpreter is running us. Children are started with
    CREATE_NO_WINDOW, so they get no console, but unlike pythonw they still have real
    stdout/stderr to send to their log file.
    """
    exe = Path(sys.executable)
    candidate = exe.with_name("python.exe") if exe.name.lower() == "pythonw.exe" else exe
    return str(candidate if candidate.exists() else exe)


def _url(port: int, path: str = "") -> str:
    return f"http://127.0.0.1:{port}{path}"


def server_alive(port: int, timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(_url(port, "/api/health"), timeout=timeout) as resp:
            return json.loads(resp.read()).get("service") == "LiquidityPulse"
    except Exception:
        return False


def recorder_feed_running() -> bool:
    """True if the Record Depth task's ws_feed holds the depth recorder lock."""
    lock = WORKSPACE / "depth_history" / ".recorder.lock"
    try:
        pid = int(lock.read_text().strip().split()[0])
    except Exception:
        return False
    try:
        from runlock import _pid_alive  # type: ignore
        return _pid_alive(pid)
    except Exception:
        return False


def start_hidden(name: str, args: List[str]) -> subprocess.Popen:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = open(LOG_DIR / f"app_{name}.log", "a", encoding="utf-8", buffering=1)
    log.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} starting {name} =====\n")
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    proc = subprocess.Popen(
        [_console_python(), *args],
        cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        env=env, creationflags=CREATE_NO_WINDOW,
    )
    logger.info(f"Started {name} (pid {proc.pid})")
    return proc


def request_refresh(port: int) -> None:
    try:
        req = urllib.request.Request(_url(port, "/api/refresh"), data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=5):
            pass
        logger.info("Requested a telemetry refresh.")
    except Exception as err:
        logger.warning(f"Refresh request failed: {err}")


def find_browser() -> Optional[Path]:
    for path in BROWSER_CANDIDATES:
        if path.exists():
            return path
    return None


def open_window(port: int) -> Optional[subprocess.Popen]:
    """
    Opens the app window and returns the browser process, or None if no Chromium
    browser was found (then the default browser opens a normal tab instead).
    """
    browser = find_browser()
    if browser is None:
        import webbrowser
        webbrowser.open(_url(port))
        return None
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    args = [
        str(browser),
        f"--app={_url(port)}",
        f"--user-data-dir={PROFILE_DIR}",
        "--window-size=1600,1000",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-mode",
        "--disable-features=msEdgeStartupBoost",
    ]
    return subprocess.Popen(args, creationflags=CREATE_NO_WINDOW)


def wait_for_window_closed(proc: subprocess.Popen) -> None:
    """
    Waits until no browser process is using our dedicated profile. Normally that is
    simply the launched process exiting; the extra check covers the browser handing the
    window to a process it started itself.
    """
    proc.wait()
    while _profile_in_use():
        time.sleep(2)


def _profile_in_use() -> bool:
    if os.name != "nt":
        return False
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' OR Name='chrome.exe'\" | "
             "Select-Object -ExpandProperty CommandLine"],
            capture_output=True, text=True, timeout=20, creationflags=CREATE_NO_WINDOW,
        ).stdout
    except Exception:
        return False
    return str(PROFILE_DIR).lower() in out.lower()


def stop(proc: subprocess.Popen, name: str) -> None:
    """
    Stop a child and everything it started. On Windows a venv's python.exe is a small
    redirector that runs the real interpreter as its own child, so terminating only the
    process we launched would leave the actual server running, orphaned.
    """
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       capture_output=True, creationflags=CREATE_NO_WINDOW)
    elif proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
    logger.info(f"Stopped {name}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Liquidity-Pulse desktop launcher")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--no-window", action="store_true",
                        help="Start the services but open no window (testing)")
    args = parser.parse_args()

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        handlers=[logging.FileHandler(LOG_DIR / "app_launcher.log", encoding="utf-8")],
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    # Already open: just show another window onto it and leave the services alone.
    if server_alive(args.port):
        logger.info("Dashboard already running; opening a window onto it.")
        if not args.no_window:
            open_window(args.port)
        return

    started: List[tuple] = []
    try:
        server = start_hidden("server", [str(SRC / "server.py"), "--port", str(args.port)])
        started.append((server, "server"))

        if recorder_feed_running():
            logger.info("Record Depth task is running the live feed; not starting another.")
        else:
            feed = start_hidden("feed", [str(SRC / "ws_feed.py")])
            started.append((feed, "feed"))

        deadline = time.time() + 30
        while not server_alive(args.port):
            if server.poll() is not None:
                logger.error("Server exited during start-up; see workspace/logs/app_server.log")
                return
            if time.time() > deadline:
                logger.error("Server did not answer within 30s; see workspace/logs/app_server.log")
                return
            time.sleep(0.3)

        request_refresh(args.port)

        if args.no_window:
            logger.info("--no-window: serving until interrupted.")
            while server.poll() is None:
                time.sleep(1)
            return

        window = open_window(args.port)
        if window is None:
            logger.info("No Edge/Chrome found; opened a normal browser tab. "
                        "Services keep running until this launcher is stopped.")
            while server.poll() is None:
                time.sleep(1)
            return

        wait_for_window_closed(window)
        logger.info("Window closed.")
    except KeyboardInterrupt:
        pass
    finally:
        for proc, name in reversed(started):
            stop(proc, name)


if __name__ == "__main__":
    main()
