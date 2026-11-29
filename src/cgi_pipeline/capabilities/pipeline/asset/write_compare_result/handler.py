import json
from pathlib import Path
import time

from cgi_pipeline.contracts import make_api_receipt
from cgi_pipeline.core.bootstrap import cfg
from cgi_pipeline.core.compare_result_io import save_compare_document, summarize_compare_outcomes
from cgi_pipeline.core.task_audit import find_audit_file, read_entries, task_state


def _comparison_output(task_id, context):
    entries = read_entries(find_audit_file(task_id, Path(cfg.PROJECT_ROOT) / 'audit'))
    state = task_state(entries)
    workspace_id = context.extras.get('workspace_id')
    run_dir = Path(context.run_dir).resolve()
    if (not workspace_id or not context.run_dir or state.get('status') != 'SUCCESS' or
            state.get('workspace_id') != workspace_id or not state.get('run_dir') or
            Path(state['run_dir']).resolve() != run_dir):
        raise ValueError('Expected a successful scene comparison task in the current workspace.')
    for row in reversed(entries):
        if row.get('status') == 'TASK_RUNNING':
            break
        if (row.get('status') == 'STEP_SUCCESS' and
                row.get('api_id') == 'maya.asset.maya_compare_asset_in_scene'):
            receipt = json.loads(row['detail'])
            result = receipt.get('output') or {}
            if isinstance(result.get('compare_result'), dict) and isinstance(result.get('nonrig_meshes'), list):
                return result
    raise ValueError('The task has no complete Maya scene comparison receipt.')


def execute(params, context):
    started = time.perf_counter()
    result = params.get('compare_result')
    task_id = params.get('compare_task_id')
    if (result is None) == (not task_id):
        raise ValueError('Supply exactly one of compare_result and compare_task_id.')
    output_path = params['output_path']
    metrics = {}
    if task_id:
        comparison = _comparison_output(task_id, context)
        target = Path(output_path)
        if not target.is_absolute() or not target.resolve().is_relative_to(Path(context.run_dir).resolve()):
            raise ValueError('The comparison report must be written inside the current workspace.')
        meshes = comparison['nonrig_meshes']
        result = dict(comparison['compare_result'], nonrig_meshes=meshes)
        metrics = summarize_compare_outcomes(result['compare'])
        metrics['nonrig_count'] = len(meshes)
    path = save_compare_document(output_path, result)
    output = {'output_path': path}
    if metrics:
        output['metrics'] = metrics
    return make_api_receipt(context.extras['_api_id'], context.extras['_api_version'], 'SUCCESS',
                            started, output=output, artifacts=[path])
