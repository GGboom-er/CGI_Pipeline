"""Host-free adapter; proxy plan semantics stay with the existing Maya owner."""
import json
import time

from cgi_pipeline import catalog
from cgi_pipeline.contracts import make_api_receipt, validate_params
from cgi_pipeline.capabilities.maya.asset.proxy_rig import safety
from cgi_pipeline.capabilities.maya.asset.proxy_rig.decision_plan import compile_plan

API_ID = 'pipeline.rig.proxy_plan'
VERSION = '1.0.2'


def execute(params, context):
    started = time.perf_counter()
    try:
        inventory_path = safety.managed(params['inventory_path'], suffix={'.json'})
        snapshot = json.loads(inventory_path.read_text(encoding='utf-8'))
        candidate = safety.output_path(params['output_path'], params['character'], snapshot['scene_path'])
        # Validate all input before producing artifacts; no scene or output file is opened.
        if bool(params.get('decisions')) == bool(params.get('decisions_path')):
            raise ValueError('Provide decisions or decisions_path, exclusively')
        decisions = params.get('decisions')
        if params.get('decisions_path'):
            decisions = json.loads(safety.managed(params['decisions_path'], suffix={'.json'}).read_text(encoding='utf-8'))
        planned, summary = compile_plan(snapshot, params['character'], params['source_master'], decisions)
        root = safety.artifact_root({'run_dir': context.run_dir}, snapshot['scene_path'])
        port = params.get('foreground_port')
        if port is not None and (type(port) is not int or not 1 <= port <= 65535):
            raise ValueError('foreground_port must be an integer in [1,65535]')
        apply_options = params.get('apply_options', {})
        allowed = {'views', 'views_plan_path', 'panel', 'source_inventory_path', 'reuse_recipe_path',
                   'reference_views_path', 'reuse_views_path', 'reuse_geometry'}
        if not isinstance(apply_options, dict) or set(apply_options) - allowed:
            raise ValueError('Unsupported apply_options: ' + ', '.join(sorted(set(apply_options) - allowed)))
        if apply_options.get('views') and apply_options.get('views_plan_path'):
            raise ValueError('Choose views or views_plan_path')
        validate_params(catalog.snapshot()[0]['maya.asset.proxy_rig'], apply_options)
        path = safety.write_report(root, 'decision_plan', planned)
        binding = dict(project=context.project, asset_name=params['character'],
                       execution_mode='foreground', scene_action='continue',
                       expected_catalog_version=catalog.snapshot()[1])
        for key in ('workspace_id', 'workspace_project', 'business_task_id'):
            if context.extras.get(key):
                binding[key] = context.extras[key]
        if port is not None:
            binding['foreground_port'] = port
        next_call = dict(api_id='maya.asset.proxy_rig', **binding,
                         params=dict(apply_options, mode='apply', character=params['character'],
                                     plan_path=path, output_path=candidate.as_posix()))
        output = dict(plan_path=path, summary=summary, next_call=next_call,
                      mcp_call_template={'tool': 'execute_api', 'arguments': {'params': next_call}},
                      requires_binding=[] if port is not None else ['foreground_port'],
                      validation='Inventory plan validation only; apply checks the live scene and binding. Visual review remains required.')
        return make_api_receipt(API_ID, VERSION, 'SUCCESS', started, input_data={'params': dict(params)},
                                output=output, artifacts=[path])
    except (ValueError, KeyError, TypeError, OSError) as exc:
        return make_api_receipt(API_ID, VERSION, 'BLOCKED', started, input_data={'params': dict(params)},
                                error_code='PROXY_PLAN_INVALID', error=str(exc),
                                recovery_hint='Correct the decisions using the current full inventory; do not reopen Maya for plan generation.')
