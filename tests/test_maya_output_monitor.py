import os
import sqlite3
import sys
import time
from types import ModuleType, SimpleNamespace

import pytest

from cgi_pipeline.hosts.maya import output_log
from cgi_pipeline.server.maya_output_monitor import MayaOutputMonitor


def test_read_filters_by_session_severity_age_and_limit(tmp_path):
    log = output_log.OutputLog(tmp_path / "maya.sqlite3")
    assert log.read("not-connected")["listener"] == "NOT_RECORDED"
    log.initialize()
    now = 1_000_000
    log.flush("maya-first", 11, [
        (now - 200, "error", "older error"),
        (now - 4, "warning", "last warning"),
        (now - 2, "error", "last error"),
    ], dropped=2, now=now)
    log.flush("maya-second", 12, [(now - 1, "error", "other session")], now=now)

    page = log.read("maya-first", severity="error", since_minutes=10, limit=1, now=now)
    assert page["listener"] == "ACTIVE"
    assert [row["message"] for row in page["entries"]] == ["last error"]
    assert page["has_more"] is True
    assert page["dropped"] == 2
    current = log.read("maya-first", since_minutes=1, now=now)
    assert [row["message"] for row in current["entries"]] == ["last error", "last warning"]
    assert log.read("maya-second", now=now + 90)["listener"] == "INACTIVE"


def test_seven_day_expiry_physically_clears_the_database_content(tmp_path):
    log = output_log.OutputLog(tmp_path / "maya.sqlite3")
    log.initialize()
    now = 2_000_000
    cutoff = now - output_log.RETENTION_SECONDS
    expired = "old maya manual error ef79482f8da4"
    log.flush("maya", 11, [(cutoff, "error", expired), (cutoff + 1, "error", "keep")], now=now)

    assert expired.encode() in log.path.read_bytes()
    view = log.read("maya", since_minutes=10080, now=now)
    assert [row["message"] for row in view["entries"]] == ["keep"]
    assert log.expire(now=now) == 1
    with sqlite3.connect(log.path) as db:
        assert db.execute("SELECT message FROM maya_output").fetchall() == [("keep",)]
    assert expired.encode() not in log.path.read_bytes()


def test_install_captures_output_between_calls_and_is_idempotent(tmp_path, monkeypatch):
    callbacks = {}
    command_message = SimpleNamespace(kHistory=0, kDisplay=1, kInfo=2, kWarning=3, kError=4,
                                      kResult=5, kStackTrace=6)
    def add(callback):
        key = len(callbacks) + 1
        callbacks[key] = callback
        return key
    command_message.addCommandOutputCallback = add
    om = SimpleNamespace(MCommandMessage=command_message,
                         MMessage=SimpleNamespace(removeCallback=callbacks.pop))
    maya_api = ModuleType("maya.api")
    maya_api.OpenMaya = om
    maya = ModuleType("maya")
    maya.api = maya_api
    monkeypatch.setitem(sys.modules, "maya", maya)
    monkeypatch.setitem(sys.modules, "maya.api", maya_api)
    monkeypatch.setattr(sys, output_log.SESSION_MARKER, None, raising=False)
    path = tmp_path / "maya.sqlite3"

    with pytest.raises(RuntimeError, match="target PID changed"):
        output_log.install(path, "wrong", os.getpid() + 1)
    assert not callbacks

    assert output_log.install(path, "Maya", os.getpid()) is True
    listener = getattr(sys, output_log.SESSION_MARKER)
    try:
        assert output_log.install(path, "Maya", os.getpid()) is True
        assert len(callbacks) == 1
        # A live Maya may still have the previous release installed in memory.
        listener.version = 1
        assert output_log.install(path, "Maya", os.getpid()) is True
        replacement = getattr(sys, output_log.SESSION_MARKER)
        assert replacement is not listener and list(callbacks) == [2]
        listener.writer.join(timeout=3)
        listener = replacement

        expected = {
            "command": "MEL command echo",
            "display": "  indented print output",
            "info": "build info",
            "warning": "manual MEL warning",
            "error": "manual Python error",
            "result": "evaluation result",
            "stack_trace": "Python traceback",
        }
        for index, message in enumerate(expected.values()):
            callbacks[2](message + "\r\n", index, None)
        callbacks[2]("unknown event", 99, None)
        log = output_log.OutputLog(path)
        deadline = time.monotonic() + 3
        while len(log.read("Maya")["entries"]) != 7 and time.monotonic() < deadline:
            time.sleep(0.02)
        messages = {e["message_type"]: e["message"] for e in log.read("Maya")["entries"]}
        assert messages == expected
        for kind, message in expected.items():
            page = log.read("Maya", message_type=kind)
            assert [e["message"] for e in page["entries"]] == [message]
            assert page["entries"][0]["severity"] == (kind if kind in {"warning", "error"} else None)
        assert log.read("Maya")["listener_version"] == output_log.LISTENER_VERSION
    finally:
        listener.close()
        listener.writer.join(timeout=3)


def test_monitor_attaches_existing_and_later_maya_independently(tmp_path):
    log = output_log.OutputLog(tmp_path / "maya.sqlite3")
    maya = [{"session_id": "external", "pid": 101, "port": 7001, "state": "LIVE"}]
    calls = []

    def attach(row, path):
        assert path == log.path
        calls.append(row["session_id"])
        log.flush(row["session_id"], row["pid"])
        return True

    monitor = MayaOutputMonitor(log, discover=lambda: maya, attach=attach)
    monitor.poll(now=1)
    maya.extend([
        {"session_id": "alternate-port", "pid": 101, "port": 7003, "state": "LIVE"},
        {"session_id": "gui", "pid": 102, "port": 7002, "state": "PORT_LISTENING"},
        {"session_id": "starting", "pid": 103, "port": 7004, "state": "STARTING"},
    ])
    monitor.poll(now=4)
    monitor.poll(now=20)
    assert calls == ["external", "gui"]


def test_busy_session_retries_without_stalling_another_session(tmp_path):
    log = output_log.OutputLog(tmp_path / "maya.sqlite3")
    maya = [
        {"session_id": "first", "pid": 101, "port": 7001, "state": "LIVE"},
        {"session_id": "second", "pid": 102, "port": 7002, "state": "LIVE"},
    ]
    calls = []

    def attach(row, path):
        key = row["session_id"]
        calls.append(key)
        if key == "first" and calls.count(key) == 1:
            return False
        log.flush(key, row["pid"])
        return True

    monitor = MayaOutputMonitor(log, discover=lambda: maya, attach=attach)
    monitor.poll(now=1)
    monitor.poll(now=4)
    monitor.poll(now=12)
    assert calls == ["first", "second", "first"]


def test_upgrade_preserves_v1_history_and_reattaches_a_healthy_old_listener(tmp_path):
    log = output_log.OutputLog(tmp_path / "maya.sqlite3")
    now = time.time()
    with sqlite3.connect(log.path) as db:
        db.executescript("""
            CREATE TABLE maya_sessions (
                session_id TEXT PRIMARY KEY, pid INTEGER NOT NULL,
                attached_at REAL NOT NULL, last_seen REAL NOT NULL,
                dropped INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE maya_output (
                id INTEGER PRIMARY KEY, session_id TEXT NOT NULL,
                recorded_at REAL NOT NULL, severity TEXT NOT NULL, message TEXT NOT NULL
            );
        """)
        db.execute("INSERT INTO maya_sessions VALUES ('existing', 123, ?, ?, 0)", (now - 100, now))
        db.execute("INSERT INTO maya_output VALUES (1, 'existing', ?, 'error', 'old error')", (now - 60,))

    assert log.read("existing")["listener"] == "UPGRADE_PENDING"
    log.initialize()
    assert "existing" not in log.active_sessions()
    attached = []
    def attach(row, path):
        attached.append(row["pid"])
        log.flush(row["session_id"], row["pid"], [(now + 1, "command", "new echo")], now=now + 1)
        return True
    discovery = lambda: [{"session_id": "existing", "pid": 123, "port": 7001, "state": "LIVE"}]
    monitor = MayaOutputMonitor(log, discover=discovery, attach=attach)
    monitor.poll(now=1)
    monitor.poll(now=20)
    assert attached == [123]
    page = log.read("existing", now=now + 2)
    assert page["listener"] == "ACTIVE"
    assert page["attached_at"] == output_log._utc(now - 100)
    assert [(e["message_type"], e["message"]) for e in page["entries"]] == [
        ("command", "new echo"), ("error", "old error")]
