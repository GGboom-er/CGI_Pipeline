"""Whole-request mutations; native undo chunks are owned by a unique name."""
from __future__ import annotations

import math
import uuid


def items(params, key="items", default=200, hard_max=2000, allow_empty=False):
    maximum = params.get("max_items", default)
    if type(maximum) is not int or maximum < 1 or (hard_max is not None and maximum > hard_max):
        raise ValueError("max_items must be a positive integer within the declared request budget")
    values = params.get(key)
    if not isinstance(values, list) or (not values and not allow_empty):
        raise ValueError(f"{key} must be a {'possibly empty' if allow_empty else 'nonempty'} array")
    if len(values) > maximum:
        raise ValueError(f"{key} exceeds max_items ({len(values)} > {maximum}); no writes performed")
    return values


def mutate(cmds, name, operation, verify=None, *, recovery=None):
    if cmds.undoInfo(query=True, state=True) is False:
        raise ValueError("Native undo must be enabled before a scene mutation")
    owned = name + "_" + uuid.uuid4().hex
    cmds.undoInfo(openChunk=True, chunkName=owned)
    try:
        try:
            result = operation()
            if verify is not None:
                verify(result)
        finally:
            cmds.undoInfo(closeChunk=True)
    except BaseException as original:
        # An empty failed chunk must never undo a preceding user operation.
        empty = cmds.undoInfo(query=True, undoQueueEmpty=True)
        top = cmds.undoInfo(query=True, undoName=True)
        if empty is not True and (top == owned or top is None):
            try:
                cmds.undo()
                if recovery is not None:
                    recovery['rolled_back'] = True
            except Exception as recovery:
                raise RuntimeError(f"{original}; owned rollback failed: {recovery}") from original
        raise
    return result


def finite_values(value):
    if isinstance(value, (list, tuple)):
        return all(finite_values(v) for v in value)
    return not isinstance(value, float) or math.isfinite(value)


def equivalent(a, b, tolerance=1e-7, relative_tolerance=0):
    if isinstance(a, (list, tuple)) and len(a) == 1 and isinstance(a[0], (list, tuple)):
        a = a[0]
    if isinstance(b, (list, tuple)) and len(b) == 1 and isinstance(b[0], (list, tuple)):
        b = b[0]
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(equivalent(x, y, tolerance, relative_tolerance) for x, y in zip(a, b))
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(a, b, rel_tol=relative_tolerance, abs_tol=tolerance)
    return a == b


def set_value(cmds, plug, value, value_type=""):
    if not finite_values(value):
        raise ValueError(f"Nonfinite attribute value: {plug}")
    if value_type in {"doubleArray", "Int32Array", "pointArray", "vectorArray"}:
        cmds.setAttr(plug, len(value), *value, type=value_type)
    elif value_type and value_type != "string" and isinstance(value, (list, tuple)):
        if value_type == "matrix" and len(value) == 1 and isinstance(value[0], (list, tuple)):
            value = value[0]
        cmds.setAttr(plug, *value, type=value_type)
    elif value_type:
        cmds.setAttr(plug, value, type=value_type)
    elif isinstance(value, (list, tuple)):
        cmds.setAttr(plug, *value)
    else:
        cmds.setAttr(plug, value)
