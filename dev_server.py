#!/usr/bin/env python3
"""Local development supervisor for LocalOverleaf Lite.

It watches only application code and the web UI.  Project data is deliberately
outside the watch set, so edits to a linked LaTeX project never cause a server
restart or a browser refresh.
"""

from __future__ import annotations

import signal
import subprocess
import sys
import time
from pathlib import Path


APP_ROOT = Path(__file__).resolve().parent
ENTRYPOINT = APP_ROOT / "app.py"
WATCH_TARGETS = (APP_ROOT / "app.py", APP_ROOT / "project_app.py", APP_ROOT / "dev_server.py", APP_ROOT / "web")
POLL_SECONDS = 0.35
SETTLE_SECONDS = 0.25
STOP_TIMEOUT_SECONDS = 5
stopping = False


def watched_snapshot():
    """Return a small, deterministic fingerprint of application files only."""
    snapshot = []
    for target in WATCH_TARGETS:
        paths = (target,) if target.is_file() else target.rglob("*")
        for path in paths:
            if not path.is_file() or path.name.startswith("."):
                continue
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            snapshot.append((path.relative_to(APP_ROOT).as_posix(), stat.st_mtime_ns, stat.st_size))
    return tuple(sorted(snapshot))


def stop_child(child):
    if child is None or child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def handle_stop(_signum, _frame):
    global stopping
    stopping = True


def main():
    signal.signal(signal.SIGINT, handle_stop)
    signal.signal(signal.SIGTERM, handle_stop)
    child = None
    snapshot = watched_snapshot()
    pending_snapshot = None
    pending_since = None
    try:
        while not stopping:
            if child is None or child.poll() is not None:
                if child is not None:
                    print("[hot reload] application stopped; waiting for a code update", flush=True)
                child = subprocess.Popen([sys.executable, str(ENTRYPOINT)], cwd=APP_ROOT)
                snapshot = watched_snapshot()
                pending_snapshot = None
                pending_since = None

            time.sleep(POLL_SECONDS)
            current = watched_snapshot()
            if current == snapshot:
                pending_snapshot = None
                pending_since = None
                continue
            if current != pending_snapshot:
                pending_snapshot = current
                pending_since = time.monotonic()
                continue
            if time.monotonic() - pending_since < SETTLE_SECONDS:
                continue

            print("[hot reload] application code changed; restarting local server", flush=True)
            stop_child(child)
            child = None
            snapshot = current
            pending_snapshot = None
            pending_since = None
    finally:
        stop_child(child)


if __name__ == "__main__":
    main()
