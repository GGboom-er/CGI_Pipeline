"""Effect-based public routing, with explicit variants for reviewed query branches."""
from cgi_pipeline.contracts import ApiContractError, validate_params

QUERY_ACTIONS = {
    'maya.animation.curves.manage': 'query',
    'maya.animation.expressions.manage': 'list',
    'maya.animation.keyframes.manage': 'query',
    'maya.animation.poses.manage': 'list',
    'maya.animation.time.manage': 'query',
    'maya.rig.driven_keys.manage': 'query',
}
# Only reviewed branches qualify; inspect/dry_run labels alone never establish purity.
READ_BRANCHES = {
    'maya.asset.maya_master_cleanup': ('mode', 'check'),
    'maya.rig.skeleton.normalize_scales': ('dry_run', True),
    'maya.rig.controller_tags': ('mode', 'inspect'),
    'maya.rig.reference.update': ('operation', 'preview'),
    'maya.scene.display.inherit': ('mode', 'inspect'),
}
SPECIAL = {
    'pipeline.graph.validate_delta': 'compare_data',
    'blender.asset.blender_export_abc': 'export_asset',
    'pipeline.session.discover': 'list_sessions',
    'pipeline.runtime.start': 'start_session',
    'pipeline.runtime.stop': 'stop_session',
    'pipeline.runtime.release': 'release_workspace',
    'pipeline.runtime.status': 'maintain_runtime',
    'pipeline.gui_session.manage': 'start_session',
    'pipeline.window.discover': 'list_windows',
    'pipeline.window.capture': 'capture_window',
    'pipeline.workspace.adopt': 'adopt_workspace',
    'pipeline.workspace.relocate': 'relocate_workspace',
    'maya.asset.mesh_reduce': 'build_asset',
    'maya.asset.rename_asset': 'save_scene',
    'maya.asset.maya_freeze_transforms': 'edit_scene',
    'maya.rig.maya_fix_shape_names': 'edit_scene',
    'maya.rig.reference.update': 'edit_scene',
    'maya.rig.skin.set_weights': 'edit_scene',
    'maya.asset.maya_open_scene': 'open_scene',
    'blender.asset.blender_open_scene': 'open_scene',
    'maya.asset.save_scene': 'save_scene',
    'blender.asset.save_scene': 'save_scene',
    'ue.editor.action.invoke': 'invoke_editor',
}

def route(spec, values=None):
    api_id = spec['api_id']
    if api_id == 'pipeline.workspace.relocate' and values:
        return {'preview': 'preview_relocation', 'apply': 'relocate_workspace',
                'reconcile': 'recover_relocation'}[values.get('mode', 'preview')]
    if api_id == 'pipeline.gui_session.manage' and values:
        return {'start': 'start_session', 'stop': 'stop_session',
                'status': 'get_session', 'reconcile': 'reconcile_session'}[values['action']]
    if values and api_id == 'maya.asset.mesh_reduce' and values.get('mode') == 'analyze':
        return 'export_asset'  # The numerical analyzer writes request/result files under its workdir.
    if values and api_id in READ_BRANCHES:
        field, value = READ_BRANCHES[api_id]
        if values.get(field) == value:
            return 'inspect_scene'
    if values and api_id == 'maya.rig.skin.query_weights' and values.get('data_format', 'rows') != 'npz':
        return 'inspect_scene'
    if values and api_id == 'maya.scene.geometry.fit_chain_evidence' and values.get('write_views') is False:
        return 'inspect_scene'
    if api_id == 'maya.asset.proxy_rig' and values:
        return {'inspect': 'export_asset', 'preview': 'export_asset', 'prepare': 'edit_scene',
                'finalize_preview': 'inspect_scene', 'apply': 'build_asset', 'finalize': 'build_asset'}[values['mode']]
    if api_id == 'maya.rig.maya_clean_skinweights' and values:
        if values.get('mode') == 'inspect':
            return 'inspect_scene'
        if values.get('method') == 'ng_proportional':
            return 'edit_scene'
    if api_id in SPECIAL:
        return SPECIAL[api_id]
    effects = spec.get('effects', {})
    if 'code_execute' in effects:
        return 'run_script'
    if 'unknown' in effects:
        raise ApiContractError('Unclassified effects require an explicit public routing contract')
    if 'capture_viewport' in api_id:
        return 'capture_view'
    if spec['executor'] == 'pipeline':
        return 'inspect_files' if spec['access'] == 'read' else 'write_files'
    if values and api_id in QUERY_ACTIONS and values.get('action') == QUERY_ACTIONS[api_id]:
        return 'inspect_scene'
    if spec['access'] == 'read' and not {'scene_write', 'file_write'}.intersection(effects):
        return 'inspect_scene'
    if 'file_write' in effects:
        return 'build_asset' if 'scene_write' in effects else 'export_asset'
    if 'file_read' in effects and 'scene_write' in effects:
        return 'import_asset'
    return 'edit_scene'

class InvalidApiParameters(ApiContractError):
    code = "API_PARAMS_INVALID"


def require_scope(spec, values, tool):
    try:
        normalized = validate_params(spec, values)
    except ApiContractError as exc:
        raise InvalidApiParameters(str(exc)) from exc
    expected = route(spec, normalized)
    if tool != expected:
        raise ApiContractError(f"{spec['api_id']} with these parameters belongs to {expected}; received {tool}")
    return normalized


def variants(spec):
    """Use the same selector for discovery, templates and admission."""
    api_id = spec['api_id']
    if api_id == 'maya.rig.maya_clean_skinweights':
        return [('inspect_scene', {'mode': 'inspect'}),
                ('edit_scene', {'mode': 'apply', 'method': 'ng_proportional'}),
                ('build_asset', {'mode': 'apply', 'method': 'dair_inspired'})]
    if api_id in QUERY_ACTIONS or api_id == 'pipeline.gui_session.manage':
        key = 'action'
    elif api_id in ('maya.asset.mesh_reduce', 'maya.asset.proxy_rig', 'pipeline.workspace.relocate'):
        key = 'mode'
    elif api_id in READ_BRANCHES:
        key = READ_BRANCHES[api_id][0]
    elif api_id == 'maya.rig.skin.query_weights':
        key = 'data_format'
    elif api_id == 'maya.scene.geometry.fit_chain_evidence':
        return [('inspect_scene', {'write_views': False}), ('export_asset', {'write_views': True})]
    else:
        return [(route(spec), {})]
    definition = spec['inputs'][key]
    choices = [True, False] if definition.get('type') == 'boolean' else definition['choices']
    return [(route(spec, {key: value}), {key: value}) for value in choices]
