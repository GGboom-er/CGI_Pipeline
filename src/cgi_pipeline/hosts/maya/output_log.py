"""Seven-day Script Editor output storage and an in-process Maya callback."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
from queue import Empty, Full, Queue
import sqlite3
import sys
from threading import Event, Thread
import time
from typing import Literal


RETENTION_SECONDS = 7 * 24 * 60 * 60
HEARTBEAT_SECONDS = 15
SESSION_MARKER = "_cgi_maya_output_listener"
MAX_MESSAGE_CHARS = 16384
LISTENER_VERSION = 2
MayaMessageType = Literal["all", "command", "display", "info", "warning", "error", "result", "stack_trace"]
_MESSAGE_TYPES = {
    "kHistory": "command",
    "kDisplay": "display",
    "kInfo": "info",
    "kWarning": "warning",
    "kError": "error",
    "kResult": "result",
    "kStackTrace": "stack_trace",
}
_DIAGNOSTIC_TYPES = frozenset({"warning", "error"})


def _utc(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


class OutputLog:
    """One local database. Maya processes append, and the HTTP server reads and expires rows."""

    def __init__(self, path):
        self.path = Path(path)

    def _connect(self, *, readonly=False):
        target = self.path.resolve().as_uri() + "?mode=ro" if readonly else self.path
        connection = sqlite3.connect(target, timeout=2, uri=readonly)
        connection.row_factory = sqlite3.Row
        return connection

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS maya_sessions (
                    session_id TEXT PRIMARY KEY, pid INTEGER NOT NULL,
                    attached_at REAL NOT NULL, last_seen REAL NOT NULL,
                    dropped INTEGER NOT NULL DEFAULT 0,
                    listener_version INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS maya_output (
                    id INTEGER PRIMARY KEY, session_id TEXT NOT NULL,
                    recorded_at REAL NOT NULL, severity TEXT NOT NULL, message TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS maya_output_session
                    ON maya_output(session_id, recorded_at DESC, id DESC);
                CREATE INDEX IF NOT EXISTS maya_output_retention ON maya_output(recorded_at);
            """)
            # Retain the original seven-day records and upgrade already attached Maya processes.
            db.execute("BEGIN IMMEDIATE")
            columns = {column["name"] for column in db.execute("PRAGMA table_info(maya_sessions)")}
            if "listener_version" not in columns:
                db.execute("ALTER TABLE maya_sessions ADD COLUMN listener_version INTEGER NOT NULL DEFAULT 1")

    def flush(self, session_id, pid, events=(), *, dropped=0, now=None):
        now = time.time() if now is None else now
        with closing(self._connect()) as db, db:
            db.execute("""
                INSERT INTO maya_sessions(session_id, pid, attached_at, last_seen, dropped, listener_version)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET last_seen=excluded.last_seen,
                    dropped=MAX(maya_sessions.dropped, excluded.dropped),
                    listener_version=MAX(maya_sessions.listener_version, excluded.listener_version)
            """, (session_id, pid, now, now, dropped, LISTENER_VERSION))
            db.executemany("""
                INSERT INTO maya_output(session_id, recorded_at, severity, message)
                VALUES (?, ?, ?, ?)
            """, ((session_id, *event) for event in events))

    def expire(self, *, now=None):
        cutoff = (time.time() if now is None else now) - RETENTION_SECONDS
        with closing(self._connect()) as db, db:
            # Overwrite deleted payloads in SQLite pages. No output is copied to CGI's task audit.
            db.execute("PRAGMA secure_delete=ON")
            deleted = db.execute("DELETE FROM maya_output WHERE recorded_at <= ?", (cutoff,)).rowcount
            db.execute("DELETE FROM maya_sessions WHERE last_seen <= ?", (cutoff,))
        return deleted

    def active_sessions(self, *, now=None):
        if not self.path.is_file():
            return set()
        stale = (time.time() if now is None else now) - 3 * HEARTBEAT_SECONDS
        with closing(self._connect(readonly=True)) as db:
            return {row[0] for row in db.execute(
                "SELECT session_id FROM maya_sessions WHERE last_seen > ? AND listener_version >= ?",
                (stale, LISTENER_VERSION))}

    def read(self, session_id, *, severity="all", message_type="all", since_minutes=60, limit=30, now=None):
        now = time.time() if now is None else now
        response = {"status": "SUCCESS", "session_id": session_id, "listener": "NOT_RECORDED",
                    "retention_days": 7, "entries": [], "has_more": False}
        if not self.path.is_file():
            return response
        cutoff = now - min(since_minutes * 60, RETENTION_SECONDS)
        where = "session_id = ? AND recorded_at > ?"
        args = [session_id, cutoff]
        # The original database column name is kept for existing log rows.
        for kind in (severity, message_type):
            if kind != "all":
                where += " AND severity = ?"
                args.append(kind)
        with closing(self._connect(readonly=True)) as db:
            session = db.execute("SELECT * FROM maya_sessions WHERE session_id = ?",
                                 (session_id,)).fetchone()
            if session is None or session["last_seen"] <= now - RETENTION_SECONDS:
                return response
            events = db.execute(f"""
                SELECT recorded_at, severity, message FROM maya_output WHERE {where}
                ORDER BY recorded_at DESC, id DESC LIMIT ?
            """, (*args, limit + 1)).fetchall()
        version = session["listener_version"] if "listener_version" in session.keys() else 1
        listener = "INACTIVE"
        if session["last_seen"] > now - 3 * HEARTBEAT_SECONDS:
            listener = "ACTIVE" if version >= LISTENER_VERSION else "UPGRADE_PENDING"
        response.update(
            listener=listener, listener_version=version,
            attached_at=_utc(session["attached_at"]), last_seen=_utc(session["last_seen"]),
            dropped=session["dropped"], has_more=len(events) > limit,
            entries=[{"timestamp": _utc(row["recorded_at"]), "message_type": row["severity"],
                      "severity": row["severity"] if row["severity"] in _DIAGNOSTIC_TYPES else None,
                      "message": row["message"]} for row in events[:limit]],
        )
        return response


class _Listener:
    def __init__(self, om, log, session_id, pid):
        self.om = om
        self.log = log
        self.session_id = session_id
        self.pid = pid
        self.version = LISTENER_VERSION
        self.pending = Queue(maxsize=4096)
        self.stopping = Event()
        self.dropped = 0
        self.types = {getattr(om.MCommandMessage, native): kind for native, kind in _MESSAGE_TYPES.items()}
        self.callback = om.MCommandMessage.addCommandOutputCallback(self._collect)
        self.writer = Thread(target=self._write, name="cgi-maya-output", daemon=True)
        self.writer.start()

    def _collect(self, message, message_type, _client_data):
        kind = self.types.get(message_type)
        if kind is None or not message.strip():
            return
        message = message.rstrip("\r\n")
        if len(message) > MAX_MESSAGE_CHARS:
            message = message[:MAX_MESSAGE_CHARS] + " [truncated]"
        try:
            self.pending.put_nowait((time.time(), kind, message))
        except Full:
            self.dropped += 1

    def _write(self):
        batch = []
        next_heartbeat = time.monotonic() + HEARTBEAT_SECONDS
        next_expiry = time.monotonic()
        while not self.stopping.is_set() or batch or not self.pending.empty():
            if len(batch) < 128:
                try:
                    batch.append(self.pending.get(timeout=0.5))
                    while len(batch) < 128:
                        batch.append(self.pending.get_nowait())
                except Empty:
                    pass
            now = time.monotonic()
            try:
                if batch or now >= next_heartbeat:
                    self.log.flush(self.session_id, self.pid, batch, dropped=self.dropped)
                    batch.clear()
                    next_heartbeat = now + HEARTBEAT_SECONDS
                if now >= next_expiry:
                    self.log.expire()
                    next_expiry = now + 300
            except sqlite3.Error:
                # Preserve the pending batch during short file locks or outages.
                if self.stopping.is_set():
                    return
                self.stopping.wait(1)

    def close(self):
        self.om.MMessage.removeCallback(self.callback)
        self.stopping.set()


def install(path, session_id, pid):
    """Called through the existing bridge on Maya's main thread. Safe across HTTP restarts."""
    if os.getpid() != pid:
        raise RuntimeError("Maya output listener target PID changed")
    from maya.api import OpenMaya as om

    current = getattr(sys, SESSION_MARKER, None)
    log = OutputLog(path)
    if (current and current.session_id == session_id and current.log.path == log.path
            and current.writer.is_alive() and getattr(current, "version", 1) >= LISTENER_VERSION):
        return True
    log.initialize()
    listener = _Listener(om, log, session_id, pid)
    try:
        log.flush(session_id, pid)
    except (sqlite3.Error, OSError):
        listener.close()
        raise
    if current:
        current.close()
    setattr(sys, SESSION_MARKER, listener)
    return True
