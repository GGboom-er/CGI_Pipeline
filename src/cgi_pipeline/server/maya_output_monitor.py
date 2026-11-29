"""Attach the Maya output listener to verified interactive sessions."""

from __future__ import annotations

import logging
from threading import Event, Thread
import time

from cgi_pipeline.hosts.maya.output_log import OutputLog
from cgi_pipeline.paths import REPOSITORY_ROOT
from cgi_pipeline.server import session_targets
from cgi_pipeline.server.foreground_client import attach_maya_output


LOG_PATH = REPOSITORY_ROOT / "logs" / "maya_output.sqlite3"
_SCAN_SECONDS = 3
_RETRY_SECONDS = 10
_EXPIRY_SECONDS = 60
logger = logging.getLogger(__name__)


class MayaOutputMonitor:
    def __init__(self, log=None, *, discover=None, attach=None):
        self.log = log if log is not None else OutputLog(LOG_PATH)
        self.discover = discover if discover is not None else self._discover
        self.attach = attach if attach is not None else attach_maya_output
        self.stop = Event()
        self.thread = Thread(target=self._run, name="cgi-maya-output-monitor", daemon=True)
        self.next_attempt = {}
        self.next_expiry = 0

    @staticmethod
    def _discover():
        return session_targets.inventory("maya", resident=False, probe_maya=False)

    def start(self):
        self.thread.start()

    def close(self):
        self.stop.set()
        self.thread.join(timeout=1)

    def _run(self):
        while not self.stop.is_set():
            try:
                self.poll()
            except Exception as exc:
                logger.warning("Maya output monitor scan failed: %s", exc)
            self.stop.wait(_SCAN_SECONDS)

    def poll(self, *, now=None):
        now = time.monotonic() if now is None else now
        if now >= self.next_expiry:
            self.log.initialize()
            self.log.expire()
            self.next_expiry = now + _EXPIRY_SECONDS
        connected = self.log.active_sessions()
        sessions = [row for row in self.discover()
                    if row.get("state") in ("LIVE", "PORT_LISTENING") and row.get("port")]
        current = {row["session_id"] for row in sessions}
        self.next_attempt = {key: value for key, value in self.next_attempt.items() if key in current}
        seen_pids = set()
        for row in sorted(sessions, key=lambda item: (item["session_id"] not in connected, item["port"])):
            key = row["session_id"]
            if row["pid"] in seen_pids:
                continue
            seen_pids.add(row["pid"])
            if self.stop.is_set():
                return
            if key in connected or now < self.next_attempt.get(key, 0):
                continue
            self.next_attempt[key] = now + _RETRY_SECONDS
            try:
                self.attach(row, self.log.path)
            except Exception as exc:
                logger.warning("Maya output listener attach failed for %s: %s", key, exc)
