"""Keep a foreground launcher alive while its local browser pages are open."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
import re
import signal
import threading
import time


STARTUP_TIMEOUT = 75
HEARTBEAT_TIMEOUT = 180
NAVIGATION_GRACE = 4


class BrowserActivity:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.wait_for_browser_until = clock() + STARTUP_TIMEOUT
        self.pages = {}
        self.lock = threading.Lock()

    def update(self, page, sequence, active):
        if not isinstance(page, str) or not re.fullmatch(r"[\da-f]{32}", page):
            raise ValueError("浏览器页面标识无效。")
        if type(sequence) is not int or not 1 <= sequence <= 10**9 or type(active) is not bool:
            raise ValueError("浏览器会话状态无效。")
        with self.lock:
            now = self.clock()
            previous, _ = self.pages.get(page, (0, 0))
            if sequence <= previous:
                return
            timeout = HEARTBEAT_TIMEOUT if active else NAVIGATION_GRACE
            self.pages[page] = (sequence, now + timeout)
            self.wait_for_browser_until = 0

    def expired(self):
        with self.lock:
            deadline = max((until for _, until in self.pages.values()),
                           default=self.wait_for_browser_until)
            return self.clock() >= deadline


@contextmanager
def launch_record(home, port):
    """Serialize launches for the requested port and advertise the current URL."""
    directory = home / "Library/Application Support/Terminal SSH Manager"
    directory.mkdir(mode=0o700, exist_ok=True, parents=True)
    path = directory / f".browser-session-{port}.lock"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+", encoding="utf-8") as record:
        os.fchmod(record.fileno(), 0o600)
        try:
            fcntl.flock(record.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield record, False
            return
        record.truncate(0)
        try:
            yield record, True
        finally:
            record.seek(0)
            record.truncate(0)
            record.flush()


def active_url(record, port):
    port_pattern = str(port) if port else r"[1-9]\d{0,4}"
    expected = rf"http://127\.0\.0\.1:{port_pattern}/#token=[\w-]{{32,80}}"
    for _ in range(30):
        record.seek(0)
        url = record.readline(180).strip()
        if re.fullmatch(expected, url):
            return url
        time.sleep(0.1)
    return None


def serve_until_closed(server, activity):
    stopping = threading.Event()

    def stop(_signum, _frame):
        stopping.set()

    handlers = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGHUP)}
    server.timeout = 0.25
    try:
        while not stopping.is_set() and not activity.expired():
            server.handle_request()
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
