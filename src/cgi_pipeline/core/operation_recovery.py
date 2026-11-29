"""Read the already-written execution result without acquiring or replaying a lane."""

import json
from pathlib import Path

from cgi_pipeline.contract_values import validate_json_value
from cgi_pipeline.contracts import ApiContractError, validate_receipt
from cgi_pipeline.core import workspace
from cgi_pipeline.core.runtime_operation import _validate_cached_identity
from cgi_pipeline.core.runtime_state import process_state
from cgi_pipeline.core.task_status import TERMINAL_STATUSES, business_status

_OWNER = ('runtime_id', 'generation', 'root')


def recover_runtime_result(task_id, link):
    """An exact audit link routes to the canonical workspace result or its owner."""
    if not all(link.get(key) for key in ('run_dir', 'workspace_id', 'workspace_project')):
        return None
    try:
        run_dir, _ = workspace._validate_run_identity(link['run_dir'], link['workspace_id'],
                                                      link['workspace_project'], link.get('business_task_id', ''))
        paths, state = workspace._operation_snapshot(run_dir, task_id)
        if not state or not isinstance(state.get('execution_attempt'), dict):
            return None
        identity = {**state, 'run_dir': str(run_dir), 'operation_dir': str(paths['operation_dir']),
                    'report_path': str(paths['report']), 'workspace_report_path': str(run_dir / 'REPORT.md')}
        _validate_cached_identity(link, identity)
        attempt = state['execution_attempt']
        route_runtime = link.get('runtime') or {}
        if not all(attempt.get(key) and route_runtime.get(key) == attempt[key] for key in _OWNER):
            return None
        result_path = paths['result']
        if not result_path.is_file():
            worker = route_runtime.get('worker') or {}
            if (worker.get('pid') == attempt.get('owner_pid') and worker.get('create_time') is not None
                    and process_state(worker, route_runtime) in {'DEAD', 'FOREIGN'}):
                return {'status': 'NEEDS_ATTENTION', 'dispatched': None,
                        'error_code': 'RUNTIME_OWNER_DIED_WITHOUT_RESULT',
                        'error': '原执行进程已不存在，规范回执未落盘，请核对原场景与产物。'}
            return None
        result = workspace._read(result_path)
        _validate_cached_identity(identity, result)
        if (result.get('task_id') != task_id or result.get('status') not in TERMINAL_STATUSES
                or any((result.get('runtime') or {}).get(key) != attempt[key] for key in _OWNER)):
            raise ValueError('Stored operation receipt identity or state differs.')
        validate_json_value(result, 'stored operation receipt', error_type=ApiContractError)
    except (ApiContractError, OSError, ValueError, KeyError, TypeError) as exc:
        return {'status': 'NEEDS_ATTENTION', 'dispatched': None, 'error_code': 'RUNTIME_RESULT_INVALID',
                'error': str(exc)}

    # A canonical runtime result includes its real business receipt in detail.
    receipt = result.get('receipt', result.get('detail'))
    if isinstance(receipt, str):
        try:
            receipt = json.loads(receipt)
        except ValueError:
            receipt = None
    if isinstance(receipt, dict) and receipt.get('api_id') and receipt.get('api_version'):
        try:
            result = {**result, 'receipt': validate_receipt(receipt, api_id=receipt['api_id'],
                                                           api_version=receipt['api_version'])}
        except ApiContractError:
            result = {**result, 'status': 'NEEDS_ATTENTION', 'dispatched': None,
                      'error_code': 'RUNTIME_RESULT_INVALID'}
    return {**result, 'status': business_status(result), 'terminal': True,
            'recovery_source': 'workspace_runtime_result', 'canonical_result_path': str(Path(result_path))}
