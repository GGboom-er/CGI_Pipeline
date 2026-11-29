"""Prepare Maya ASCII color management before the scene reaches Maya."""

import hashlib
import ntpath
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from cgi_pipeline.core import workspace
from cgi_pipeline.core.config_loader import ProjectConfigError, load_project_config
from cgi_pipeline.core.scene_session import _read_staged_origins, _record_staged_origin
from cgi_pipeline.core.workspace import WorkspaceError


_COLOR_SELECT = re.compile(
    rb'(?m)^select[ \t]+-ne[ \t]+(?:"(?:[:])?defaultColorMgtGlobals"|'
    rb':?defaultColorMgtGlobals);[ \t]*(?:\r?\n|$)'
)
_COLOR_LINE = re.compile(rb'[ \t]+setAttr[^\r\n]*;[ \t]*(?:\r?\n|$)')
_STRING_LINE = re.compile(
    rb'(?m)^[ \t]+setAttr[ \t]+"\.(?P<attr>[A-Za-z]+)"[ \t]+-type[ \t]+"string"'
    rb'[ \t]+"(?P<value>(?:\\.|[^"\\\r\n])*)";[ \t]*\r?$'
)
_ENABLED = re.compile(
    rb'(?im)^[ \t]+setAttr[ \t]+"\.(?:cfe|configFileEnabled)"[ \t]+(yes|no|true|false|0|1);[ \t]*\r?$'
)
_PATH_NAMES = {b'cfp', b'configFilePath'}
_PROFILE_FIELDS = ('cfp', 'vtn', 'vn', 'dn', 'wsn', 'otn', 'potn')
_RESOURCES = '<MAYA_RESOURCES>/'


class OcioPreparationError(WorkspaceError):
    """A staged scene could not be prepared safely for opening."""


def _color_block(data: bytes) -> tuple[int, int] | None:
    selectors = list(_COLOR_SELECT.finditer(data))
    if not selectors:
        if b'defaultColorMgtGlobals' in data:
            raise OcioPreparationError('WORKSPACE_OCIO_SCENE_UNRECOGNIZED',
                                       '无法识别 Maya ASCII 的色彩管理块。')
        return None
    if len(selectors) != 1 or re.search(rb'(?m)^setAttr[ \t]+":?defaultColorMgtGlobals\.', data):
        raise OcioPreparationError('WORKSPACE_OCIO_SCENE_UNRECOGNIZED',
                                   '场景有多处色彩管理设置，无法确认唯一安全的替换位置。')
    start = end = selectors[0].end()
    while match := _COLOR_LINE.match(data, end):
        end = match.end()
    if re.match(rb'[ \t]+setAttr\b', data[end:end + 64]):
        raise OcioPreparationError('WORKSPACE_OCIO_SCENE_UNRECOGNIZED',
                                   '色彩管理块包含无法安全识别的跨行属性。')
    return start, end


def _read_config_path(block: bytes) -> str | None:
    enabled = _ENABLED.findall(block)
    if len(enabled) > 1:
        raise OcioPreparationError('WORKSPACE_OCIO_SCENE_UNRECOGNIZED', 'OCIO 启用状态重复。')
    if enabled and enabled[0].lower() in {b'no', b'false', b'0'}:
        return None
    paths = [m['value'] for m in _STRING_LINE.finditer(block) if m['attr'] in _PATH_NAMES]
    if len(paths) > 1 or (not paths and re.search(rb'"[.](?:cfp|configFilePath)"', block)):
        raise OcioPreparationError('WORKSPACE_OCIO_SCENE_UNRECOGNIZED',
                                   '无法读取唯一的 OCIO 配置路径。')
    if not paths or not paths[0]:
        return None
    try:
        return paths[0].decode('utf-8').replace('\\\\', '\\')
    except UnicodeDecodeError as exc:
        raise OcioPreparationError('WORKSPACE_OCIO_SCENE_UNRECOGNIZED',
                                   'OCIO 路径不是可核对的 UTF-8 文本。') from exc


def _probe_config(value: str) -> str:
    if value.startswith(_RESOURCES):
        suffix = value[len(_RESOURCES):].replace('\\', '/')
        if not re.fullmatch(r'OCIO-configs/[A-Za-z0-9_.-]+/config[.]ocio', suffix):
            return 'unsupported_reference'
        if suffix.split('/')[1] in {'.', '..'}:
            return 'unsupported_reference'
        # Owned Maya GUI sessions in this release use Maya 2025.
        root = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Autodesk/Maya2025/resources'
        value = str(root / suffix)
    elif not (Path(value).is_absolute() or ntpath.isabs(value)):
        return 'unsupported_reference'
    elif value.startswith(('//', '\\\\')):
        # An asset can embed an arbitrary UNC host. Match an approved migration
        # by path without contacting that host from the staging service.
        return 'external_share'
    try:
        result = subprocess.run(
            [sys.executable, '-I', '-c',
             'import sys; from pathlib import Path\n'
             'try:\n'
             '    with Path(sys.argv[1]).open("rb") as stream:\n'
             '        ready = bool(stream.read(1))\n'
             'except OSError:\n'
             '    ready = False\n'
             'raise SystemExit(0 if ready else 1)',
             value],
            capture_output=True, timeout=3,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    except subprocess.TimeoutExpired:
        return 'timeout'
    except (OSError, ValueError):
        return 'probe_failed'
    return {0: 'available', 1: 'missing'}.get(result.returncode, 'probe_failed')


def _replacement(project: str, value: str, state: str) -> dict:
    try:
        policy = load_project_config(project).get('maya_ocio_fallback', {})
    except (FileNotFoundError, ProjectConfigError):
        policy = {}
    old_paths = policy.get('source_configs', [])
    known = any(ntpath.normcase(ntpath.normpath(old)) == ntpath.normcase(ntpath.normpath(value))
                for old in old_paths)
    if not known:
        raise OcioPreparationError(
            'WORKSPACE_OCIO_CONFIG_UNRESOLVED',
            f'OCIO 配置未能核实（{state}）：{value}。请提供可读配置或项目核准的路径映射。',
        )
    fields = policy.get('settings', {})
    if (set(fields) != set(_PROFILE_FIELDS)
            or not all(isinstance(val, str) and re.fullmatch(r'[^"\\\r\n]+', val)
                       for val in fields.values())
            or _probe_config(fields['cfp']) != 'available'):
        raise OcioPreparationError('WORKSPACE_OCIO_PROJECT_CONFIG_INVALID',
                                   f'{project} 的 OCIO 替换配置或 Maya 安装资源不可用。')
    return fields


def _replace_settings(block: bytes, fields: dict, newline: bytes) -> bytes:
    edits = {}
    for match in _STRING_LINE.finditer(block):
        name = 'cfp' if match['attr'] in _PATH_NAMES else match['attr'].decode('ascii')
        if name in fields:
            if name in edits:
                raise OcioPreparationError('WORKSPACE_OCIO_SCENE_UNRECOGNIZED',
                                           f'场景的 OCIO 属性 {name} 重复。')
            edits[name] = match.span('value')
    for name, (start, end) in sorted(edits.items(), key=lambda item: item[1][0], reverse=True):
        block = block[:start] + fields[name].encode('utf-8') + block[end:]
    for name, value in fields.items():
        if name not in edits:
            if block and not block.endswith(b'\n'):
                block += newline
            block += f'\tsetAttr ".{name}" -type "string" "{value}";'.encode('utf-8') + newline
    return block


def _prepared_copy(staged: Path, source: Path, run_dir: Path, data: bytes) -> Path:
    digest = hashlib.sha256(data).hexdigest()
    target = run_dir / f'{staged.stem[:80]}_ocio_{digest}.ma'
    metadata = run_dir / '.info'
    if metadata.is_symlink() or metadata.resolve().parent != run_dir:
        raise OcioPreparationError('WORKSPACE_STAGE_FAILED', '工作区的 .info 路径发生重定向。')
    metadata.mkdir(exist_ok=True)
    with workspace._lock(run_dir):
        if target.is_symlink() or target.resolve().parent != run_dir:
            raise OcioPreparationError('WORKSPACE_STAGE_FAILED', 'OCIO 副本路径发生重定向。')
        if target.exists():
            if not target.is_file() or target.read_bytes() != data:
                raise OcioPreparationError('WORKSPACE_STAGE_FAILED',
                                           '已有的 OCIO 开场副本内容与本次输入不符。')
        else:
            stream = tempfile.NamedTemporaryFile(dir=run_dir, suffix='.tmp', delete=False)
            temporary = Path(stream.name)
            try:
                with stream:
                    stream.write(data)
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
        origins = _read_staged_origins(run_dir)
        origin = Path(origins[staged.name]) / staged.name if staged.name in origins else source
        _record_staged_origin(origin, target, run_dir, origins)
    return target


def prepare_maya_ocio(staged: Path, source: Path, run_dir: Path, project: str) -> dict:
    data = staged.read_bytes()
    span = _color_block(data)
    if span is None:
        return {'open_path': str(staged), 'ocio': {'status': 'not_configured'}}
    start, end = span
    value = _read_config_path(data[start:end])
    if value is None:
        return {'open_path': str(staged), 'ocio': {'status': 'not_configured'}}
    state = _probe_config(value)
    if state == 'available':
        return {'open_path': str(staged), 'ocio': {'status': 'verified', 'source_config': value}}
    fields = _replacement(project, value, state)
    newline = b'\r\n' if data[start - 2:start] == b'\r\n' else b'\n'
    replacement = _replace_settings(data[start:end], fields, newline)
    result = _prepared_copy(staged, source, run_dir, data[:start] + replacement + data[end:])
    return {'open_path': str(result.resolve()), 'ocio': {
        'status': 'project_fallback', 'source_config': value,
        'target_config': fields['cfp'], 'source_config_status': state,
    }}
