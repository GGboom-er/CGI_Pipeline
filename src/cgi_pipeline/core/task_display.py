"""Business labels derived from an operation's checked inputs and registry."""

from pathlib import PureWindowsPath


def clean_label(value, limit=96):
    if not isinstance(value, str):
        return ''
    return ' '.join(value.split())[:limit]


def _file_name(value):
    return clean_label(PureWindowsPath(value).name) if isinstance(value, str) else ''


def save_title(api_id, params):
    host = {'maya.asset.save_scene': 'Maya', 'blender.asset.save_scene': 'Blender'}.get(api_id, '')
    action = {'snapshot': '保存场景快照', 'finish': '核验场景交付'}.get(params.get('action'), '保存场景')
    target = _file_name(params.get('save_path'))
    return ' '.join(part for part in (host, action, target) if part)


def stage_title(api_id):
    return {
        'maya.asset.maya_open_scene': '打开 Maya 场景',
        'blender.asset.blender_open_scene': '打开 Blender 场景',
        'pipeline.workspace.stage_scene': '准备场景工作副本',
        'maya.asset.maya_get_scene_info': '读取 Maya 场景信息',
    }.get(api_id, '')


def workflow_title(metadata, asset_name, source_path):
    name = clean_label(metadata.get('name')) or '执行已登记工作流'
    subject = clean_label(asset_name) if asset_name != 'untitled' else ''
    subject = subject or _file_name(source_path)
    return clean_label(f'{name} · {subject}' if subject else name, 210)
