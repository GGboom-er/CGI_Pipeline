"""Canonical storage namespaces shared by allocation, identity and relocation."""
from __future__ import annotations

import json
import re
from pathlib import Path, PureWindowsPath

RIG_UPDATE_NAMESPACE = 'ysj/rig_update'
RIG_UPDATE_ROOT = Path('S:/Brain/project/ysj/rig_update')
RIG_UPDATE_CATEGORIES = frozenset({'chr', 'prp'})


def rig_update_asset_segment(name: str) -> bool:
    return (isinstance(name, str)
            and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}', name) is not None
            and not PureWindowsPath(name).is_reserved())


def rig_update_workspace_for(workspace_id: str) -> Path | None:
    category, _, asset = workspace_id.partition('-')
    if category in RIG_UPDATE_CATEGORIES and rig_update_asset_segment(asset):
        return RIG_UPDATE_ROOT / category / asset
    return None


def rig_update_workspace_at(path: Path) -> Path | None:
    """Find the canonical routed workspace containing a path, without reading state."""
    root = RIG_UPDATE_ROOT
    if not root.is_absolute() or root.resolve() != root or not path.is_absolute():
        return None
    real = path.resolve()
    if real != path or not real.is_relative_to(root):
        return None
    parts = real.relative_to(root).parts
    if len(parts) < 2 or parts[0] not in RIG_UPDATE_CATEGORIES or not rig_update_asset_segment(parts[1]):
        return None
    return root.joinpath(*parts[:2])


def has_rig_update_identity(workspace: Path) -> bool:
    state_file = workspace / '.info' / 'run_state.json'
    if state_file.resolve() != state_file:
        return False
    try:
        state = json.loads(state_file.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    return (isinstance(state, dict) and state.get('project') == RIG_UPDATE_NAMESPACE
            and state.get('wf_id') == state.get('business_task_id') == f'{workspace.parent.name}-{workspace.name}'
            and state.get('asset_name') == workspace.name)


def validate_namespace(value: str) -> str:
    """Accept a project or project/flow; never sanitize identity into another path."""
    if not isinstance(value, str) or len(value) > 80:
        raise ValueError('Storage namespace must be a string.')
    parts = value.split('/')
    if len(parts) not in (1, 2) or any(
        re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}', part) is None
        or part.endswith('.') or PureWindowsPath(part).is_reserved() for part in parts
    ):
        raise ValueError('Use a project or project/flow storage namespace with safe path segments.')
    return value


def namespace_key(value: str) -> str:
    """Keep legacy keys intact; slash encoding cannot collide with valid segments."""
    return validate_namespace(value).replace('/', '%2F')
