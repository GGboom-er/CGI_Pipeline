"""Durable admission and recovery for the supported keyed writes."""
from contextlib import closing
import hashlib
import json
import sqlite3

from cgi_pipeline.core import storage_routes
from cgi_pipeline.core.task_status import business_status, is_terminal
from cgi_pipeline.paths import REPOSITORY_ROOT
from cgi_pipeline.server.http_lifecycle import lifecycle
from cgi_pipeline.server.receipt_contract import (
    IN_FLIGHT_STATUSES,
    key_identity,
    recovery_call,
    uncertain_receipt,
    validated_receipt,
    wrong_key_service,
)
from cgi_pipeline.server.shared_receipts import ReceiptOwner, allows_receipt, legacy_owner, receipt_unavailable

_VIEW_FIELDS = {"operation_key", "expected_catalog_version", "detail", "wait", "wait_timeout_sec", "poll_interval_sec"}


def _connect():
    return closing(sqlite3.connect(REPOSITORY_ROOT / "mcp-operations.sqlite3", timeout=5))


def _digest(kind, params):
    payload = params.model_dump(mode="json", exclude=_VIEW_FIELDS)
    session = getattr(params, "_session_ref", None)
    if session:
        payload["session_id"] = session["session_id"]
    serialized = json.dumps([kind, payload], sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(serialized.encode()).hexdigest()


def _read(database, key):
    return database.execute(
        "SELECT fingerprint, task_id, result FROM operations WHERE key=?", (key,)
    ).fetchone()


def _claim(key, fingerprint, task_id, owner=None):
    with _connect() as database, database:
        database.execute(
            "CREATE TABLE IF NOT EXISTS operations "
            "(key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, task_id TEXT NOT NULL, result TEXT)")
        claim = database.execute(
            "INSERT INTO operations VALUES (?, ?, ?, NULL) ON CONFLICT(key) DO NOTHING",
            (key, fingerprint, task_id),
        )
        if claim.rowcount and owner:
            _write_owner(database, task_id, owner)
        return bool(claim.rowcount), _read(database, key)


def _write_owner(database, task_id, owner):
    database.execute(
        "CREATE TABLE IF NOT EXISTS shared_workflow_owners (task_id TEXT PRIMARY KEY, project TEXT NOT NULL, "
        "workspace_project TEXT NOT NULL, workspace_id TEXT NOT NULL, business_task_id TEXT NOT NULL, "
        "workflow_id TEXT NOT NULL)"
    )
    database.execute("INSERT INTO shared_workflow_owners VALUES (?, ?, ?, ?, ?, ?)", (task_id, *owner))


def record_shared_admission(task_id, owner):
    """Pin the trusted scope of an unkeyed task before it can publish work."""
    with _connect() as database, database:
        _write_owner(database, task_id, owner)


def _read_owner(task_id):
    if not (REPOSITORY_ROOT / "mcp-operations.sqlite3").is_file():
        return None
    with _connect() as database:
        if not database.execute("SELECT 1 FROM sqlite_master WHERE name='shared_workflow_owners'").fetchone():
            return None
        row = database.execute("SELECT project, workspace_project, workspace_id, business_task_id, workflow_id "
                               "FROM shared_workflow_owners WHERE task_id=?", (task_id,)).fetchone()
    return ReceiptOwner(*row) if row else None


async def can_recover_shared(task_id, connection, audit_dir):
    if not connection or not connection.binding:
        return False
    try:
        owner = await lifecycle.run_sync(_read_owner, task_id)
        if owner is None:
            owner = await lifecycle.run_sync(legacy_owner, task_id, audit_dir)
    except (sqlite3.Error, OSError, ValueError):
        return False
    return allows_receipt(connection, owner)


def _lookup(key):
    if not (REPOSITORY_ROOT / "mcp-operations.sqlite3").is_file():
        return None
    with _connect() as database:
        if not database.execute("SELECT 1 FROM sqlite_master WHERE name='operations'").fetchone():
            return None
        return _read(database, key)


def _store(key, result):
    with _connect() as database, database:
        database.execute("UPDATE operations SET result=? WHERE key=?",
                         (json.dumps(result, ensure_ascii=False, default=str), key))


def _error(key, code, message, **fields):
    return {"status": "ERROR", "error_code": code, "error": message, **key_identity(key), **fields}


def _uncertain(result):
    status = result.get("status", "UNKNOWN")
    return (status in {"NOT_FOUND", "UNKNOWN", "TIMEOUT", "AUDIT_FAILED"}
            or status.endswith("NEEDS_ATTENTION") or status.endswith("AUDIT_FAILED")
            or "dispatched" in result and result["dispatched"] is None)


def _view(key, task_id, result):
    raw = result.get("status") if isinstance(result, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return uncertain_receipt("RECEIPT_CONTRACT_INVALID", "The operation returned no valid state.",
                                 task_id=task_id, key=key)
    if result.get("task_id", task_id) != task_id:
        return uncertain_receipt("OPERATION_RECEIPT_IDENTITY_MISMATCH",
                                 "The reported result cannot be attributed to the original CGI task.",
                                 task_id=task_id, key=key)

    status = "OUTCOME_UNKNOWN" if _uncertain(result) or not is_terminal(raw) and raw not in IN_FLIGHT_STATUSES else raw
    outcome = business_status(result) if is_terminal(raw) and status == raw else status
    if raw != outcome and outcome not in {"PARTIAL", "OUTCOME_UNKNOWN"}:
        status = outcome
    row = {**result, **key_identity(key), "status": status, "task_id": task_id,
           "business_status": outcome}
    if status == "OUTCOME_UNKNOWN":
        row.update(observed_status=raw, terminal=False)
    if status == "OUTCOME_UNKNOWN" or status in IN_FLIGHT_STATUSES:
        row["next_call"] = recovery_call(operation_key=key)
    return validated_receipt(row)


async def recover(key, read_result, *, authorized=None):
    if wrong_service := wrong_key_service(key):
        return wrong_service
    try:
        row = await lifecycle.run_sync(_lookup, key)
    except (sqlite3.Error, OSError):
        return _error(key, "OPERATION_RECEIPT_UNAVAILABLE", "The CGI operation registry is unavailable.")
    if row is None:
        return (receipt_unavailable(key) if authorized else
                _error(key, "OPERATION_NOT_FOUND", "No operation with that key exists in this CGI data root."))
    if authorized and not await authorized(row[1]):
        return receipt_unavailable(key)
    return await _recover_row(key, row, read_result)


async def _recover_row(key, row, read_result):
    _, task_id, saved = row
    if saved:
        try:
            receipt = _view(key, task_id, json.loads(saved))
        except json.JSONDecodeError:
            pass
        else:
            return await lifecycle.run_sync(storage_routes.project_result, REPOSITORY_ROOT, receipt)
    return _view(key, task_id, await read_result(task_id))


async def execute(kind, params, task_id, dispatch, read_result, *, owner=None, authorized=None):
    key = params.operation_key
    if wrong_service := wrong_key_service(key):
        return wrong_service
    try:
        fingerprint = _digest(kind, params)
    except (TypeError, ValueError):
        return _error(key, "OPERATION_ARGUMENTS_INVALID", "Operation arguments must be finite JSON.", dispatched=False)
    try:
        created, row = await lifecycle.run_sync(_claim, key, fingerprint, task_id, owner)
    except (sqlite3.Error, OSError):
        return _error(key, "OPERATION_CLAIM_UNAVAILABLE", "Operation admission unavailable. Query the key.", dispatched=False)
    if not created:
        if authorized and not await authorized(row[1]):
            return receipt_unavailable(key)
        if row[0] != fingerprint:
            return _error(key, "OPERATION_KEY_CONFLICT", "That key is already bound to another request.", dispatched=False)
        return await _recover_row(key, row, read_result)
    result = await dispatch()
    view = _view(key, task_id, result)
    if is_terminal(view["status"]):
        try:
            await lifecycle.run_sync(_store, key, result)
        except (sqlite3.Error, OSError):
            # The durable claim still suppresses replay, and the original task audit is queryable.
            pass
    return view
