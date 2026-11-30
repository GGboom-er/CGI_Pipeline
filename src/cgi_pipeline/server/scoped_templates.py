"""Bindable call examples for each public effect boundary."""
from copy import deepcopy
from cgi_pipeline.server.scope_routes import variants

SESSION_TOOLS = {'inspect_scene', 'edit_scene', 'open_scene', 'save_scene', 'capture_view',
                 'export_asset', 'import_asset', 'build_asset', 'run_script', 'invoke_editor'}


def scoped_templates(spec, version):
    result = []
    api_id = spec['api_id']
    for name, selector in variants(spec):
        bindings = []
        def field(path, definition):
            bindings.append({'path': path, **deepcopy(definition)})
            return None

        args = {}
        if name in SESSION_TOOLS or name in ('stop_session', 'reconcile_session', 'get_session'):
            description = 'Exact session_id from list_sessions or start_session'
            if spec.get('executor') == 'maya' and name in SESSION_TOOLS:
                description = 'For Maya, use selection.session_id from list_sessions(host=maya) when BOUND.'
            args['session_id'] = field(['session_id'], {'type': 'string', 'required': True,
                                                        'description': description})
        if name == 'start_session':
            gui = api_id == 'pipeline.gui_session.manage'
            args.update(kind='gui' if gui else 'resident', workspace={},
                        host='maya' if gui else field(['host'], spec['inputs']['host']))
        elif name == 'list_sessions':
            args['host'] = 'maya' if api_id == 'pipeline.gui_session.manage' else 'all'
        elif name == 'release_workspace':
            args['owner'] = {k: field(['owner', k], spec['inputs'][k])
                             for k in ('project', 'workspace_id', 'runtime_id', 'generation')}
        elif name not in ('stop_session', 'reconcile_session', 'get_session', 'maintain_runtime'):
            if name == 'edit_scene':
                args['calls'] = [{'api_id': api_id, 'params': {}}]
                values, path = args['calls'][0]['params'], ['calls', 0, 'params']
            elif name in ('run_script', 'invoke_editor'):
                values, path = args, []
            elif name in ('list_windows', 'capture_window', 'adopt_workspace', 'relocate_workspace', 'preview_relocation', 'recover_relocation'):
                args['params'] = {}
                values, path = args['params'], ['params']
            else:
                args['call'] = {'api_id': api_id, 'params': {}}
                values, path = args['call']['params'], ['call', 'params']
            for key, definition in spec['inputs'].items():
                if name in ('run_script', 'invoke_editor') and key in ('port', 'uproject'):
                    continue
                if key in selector:
                    values[key] = selector[key]
                elif api_id == 'maya.rig.skin.query_weights' and selector.get('data_format') == 'npz' and key == 'output_path':
                    values[key] = field([*path, key], dict(definition, required=True))
                elif 'default' in definition:
                    values[key] = deepcopy(definition['default'])
                elif definition.get('required'):
                    values[key] = field([*path, key], definition)
            if name in ('adopt_workspace', 'relocate_workspace', 'preview_relocation', 'recover_relocation'):
                args['workspace'] = {key: field(['workspace', key], {'type': 'string', 'required': True,
                                    'description': 'Bound maintenance workspace identity'})
                                    for key in ('workspace_id', 'business_task_id', 'workspace_project')}
            if name in ('edit_scene', 'run_script'):
                args['workspace'] = None
            if name == 'recover_relocation':
                values['original_task_id'] = field([*path, 'original_task_id'], {'type': 'string', 'required': True})
            args['expected_catalog_version'] = version
        result.append(dict(tool=name, arguments=args, requires_binding=bindings, when=selector))
    # The first suggested template follows manifest defaults when the selector is optional.
    def default_variant(template):
        return all(spec['inputs'][k].get('default') == v for k, v in template['when'].items())
    return sorted(result, key=lambda item: not default_variant(item))
