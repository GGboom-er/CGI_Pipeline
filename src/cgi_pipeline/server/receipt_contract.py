"""The published and enforced response contract for CGI writes and recovery."""

import re

from jsonschema import Draft202012Validator

from cgi_pipeline.core.task_status import SUCCESS_STATUSES, business_status

SERVICE = "cgi"
KEY_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{7,95}$"
KEY_HELP = ("Optional client-generated CGI key. Prefix new keys with cgi- and use a unique suffix. "
            "Retain the original key after a disconnect and query it with get_task_result. "
            "Previously issued unprefixed CGI keys are still accepted.")
IN_FLIGHT_STATUSES = frozenset({
    "SUBMITTED", "PENDING", "PROGRESS", "RUNNING", "STARTED", "RETRY", "QUEUED",
    "DISPATCHING", "DISPATCHED", "WAITING", "STARTING", "CANCEL_REQUESTED",
})
_STATUS_WITH_IDENTITY = SUCCESS_STATUSES | IN_FLIGHT_STATUSES | {"PARTIAL", "OUTCOME_UNKNOWN"}
_NONEMPTY = {"type": "string", "minLength": 1}

# Legacy unkeyed replies keep their existing fields. Audit, per-API output, and
# projection-specific fields remain extensible; the envelope is typed.
OPERATION_RECEIPT_SCHEMA = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {**_NONEMPTY, "description": "CGI operation state. SUCCESS is not evidence of an independent reopen."},
        "service": {"const": SERVICE, "description": "Service that produced this keyed receipt."},
        "operation_key": {"type": "string", "pattern": KEY_PATTERN,
                          "description": "The caller's original operation key, unchanged."},
        "operation_service": {"const": "brain",
                              "description": "Owner identified when a Brain key is sent to CGI."},
        "task_id": {**_NONEMPTY, "description": "CGI task identity, if one has been established."},
        "business_status": {**_NONEMPTY, "description": "Observed operation outcome, including PARTIAL or OUTCOME_UNKNOWN."},
        "observed_status": _NONEMPTY,
        "terminal": {"type": "boolean"},
        "dispatched": {"type": ["boolean", "null"],
                       "description": "Whether dispatch is evidenced. Null means it could not be determined."},
        "api_id": {"type": "string"},
        "workflow_id": {"type": "string"},
        "error_code": _NONEMPTY,
        "error": {"type": "string"},
        "audit_path": {"type": "string"},
        "report_path": {"type": "string"},
        "receipt_ref": {"type": "object"},
        "display": {
            "type": "object",
            "required": ["title", "summary", "evidence"],
            "properties": {
                "title": {**_NONEMPTY, "maxLength": 210},
                "summary": _NONEMPTY,
                "evidence": {
                    "type": "array", "maxItems": 4,
                    "items": {"type": "object", "required": ["label", "path"],
                              "properties": {"label": _NONEMPTY, "path": _NONEMPTY}},
                },
            },
        },
        "next_call": {
            "type": "object",
            "required": ["tool", "arguments"],
            "properties": {"tool": _NONEMPTY, "arguments": {"type": "object"}},
        },
    },
    "dependentRequired": {"operation_key": ["service"], "operation_service": ["operation_key"]},
    "allOf": [
        {
            "if": {"required": ["operation_key", "task_id"]},
            "then": {"required": ["business_status"]},
        },
        {
            "if": {"required": ["operation_key"], "properties": {"status": {"enum": sorted(_STATUS_WITH_IDENTITY)}}},
            "then": {"required": ["task_id", "business_status"]},
        },
        {
            "if": {"properties": {"status": {"const": "OUTCOME_UNKNOWN"}}},
            "then": {
                "required": ["task_id", "business_status", "terminal", "next_call"],
                "properties": {
                    "terminal": {"const": False}, "business_status": {"const": "OUTCOME_UNKNOWN"},
                    "next_call": {"properties": {"tool": {"const": "get_task_result"}}},
                },
            },
        },
        {
            "if": {"required": ["error_code"], "properties": {
                "error_code": {"const": "OPERATION_KEY_SERVICE_MISMATCH"},
            }},
            "then": {
                "required": ["service", "operation_key", "operation_service", "dispatched"],
                "properties": {"status": {"const": "ERROR"}, "dispatched": {"const": False}},
                "not": {"required": ["task_id"]},
            },
        },
        {
            "if": {"required": ["error_code"], "properties": {"error_code": {"enum": [
                "WORK_ORDER_CONFIRMATION_REQUIRED", "WORK_ORDER_BINDING_UNAVAILABLE", "WORK_ORDER_BINDING_CONFLICT",
                "WORKFLOW_NOT_AUTHORIZED", "WORKFLOW_INPUT_NOT_AUTHORIZED", "SHARED_RECEIPT_UNAVAILABLE",
            ]}}},
            "then": {
                "required": ["dispatched", "terminal", "error"],
                "properties": {"status": {"const": "BLOCKED"}, "terminal": {"const": True},
                               "dispatched": {"const": False}},
                "not": {"required": ["task_id"]},
            },
        },
    ],
}
_VALIDATOR = Draft202012Validator(OPERATION_RECEIPT_SCHEMA)


def key_identity(key):
    return {"service": SERVICE, "operation_key": key}


def recovery_call(**identity):
    return {"tool": "get_task_result", "arguments": {"params": identity}}


def wrong_key_service(key):
    if key is not None and key.lower().startswith("brain-"):
        return {
            "status": "ERROR",
            "error_code": "OPERATION_KEY_SERVICE_MISMATCH",
            "error": "This key belongs to Brain. Query its original Brain MCP service.",
            "operation_service": "brain",
            "dispatched": False,
            **key_identity(key),
        }
    return None


def uncertain_receipt(code, message, *, task_id=None, key=None):
    """Keep a proven identity when a receipt cannot support a business claim."""
    result = {"status": "ERROR", "error_code": code, "error": message}
    if key is not None:
        result.update(key_identity(key))
    if task_id is not None:
        result.update(status="OUTCOME_UNKNOWN", business_status="OUTCOME_UNKNOWN",
                      terminal=False, task_id=task_id,
                      next_call=recovery_call(operation_key=key) if key else recovery_call(task_id=task_id))
    return result


def validated_receipt(result):
    """Fail closed even when the MCP adapter returns a prebuilt CallToolResult."""
    if isinstance(result, dict) and result.get('error_code') == '':
        # Canonical legacy API results may have an empty error_code; the outer code is optional.
        result = {key: value for key, value in result.items() if key != 'error_code'}
    if _VALIDATOR.is_valid(result) and _consistent(result):
        return result
    task_id = result.get("task_id") if isinstance(result, dict) else None
    key = result.get("operation_key") if isinstance(result, dict) else None
    return uncertain_receipt(
        "RECEIPT_CONTRACT_INVALID",
        "CGI could not verify the receipt shape. Check the original operation before taking any further action.",
        task_id=task_id if isinstance(task_id, str) and task_id.strip() else None,
        key=key if isinstance(key, str) and re.fullmatch(KEY_PATTERN, key) else None,
    )


def _consistent(result):
    status = result['status']
    if status == 'OUTCOME_UNKNOWN':
        expected = (recovery_call(operation_key=result['operation_key']) if result.get('operation_key')
                    else recovery_call(task_id=result['task_id']))
        return result['next_call'] == expected
    if status in IN_FLIGHT_STATUSES and result.get('terminal') is True:
        return False
    if status in SUCCESS_STATUSES:
        if result.get('terminal') is False:
            return False
        receipt = result.get('receipt')
        if isinstance(receipt, dict) and receipt.get('status') not in SUCCESS_STATUSES | {'PARTIAL'}:
            return False
        actual = business_status(result)
        return result.get('business_status', actual) == actual
    return True


def expose_unknown(result):
    """Use the public unknown branch when a recorded dispatch has no confirmed outcome."""
    identity = result.get('task_id')
    if identity and 'dispatched' in result and result['dispatched'] is None and result.get('status') != 'OUTCOME_UNKNOWN':
        recovery = uncertain_receipt(result.get('error_code') or 'OUTCOME_UNKNOWN',
                                     result.get('error') or 'Only the original operation can confirm its result.',
                                     task_id=identity, key=result.get('operation_key'))
        return {**result, 'observed_status': result['status'], **recovery}
    return result
