"""User-facing projection of registered operations and their evidence."""

from pathlib import Path, PurePosixPath, PureWindowsPath

from cgi_pipeline.core.task_display import clean_label, save_title
from cgi_pipeline.core.task_status import business_status, is_success
from cgi_pipeline.server.receipt_contract import IN_FLIGHT_STATUSES


def _summary(status, dispatched, has_output):
    if status == 'PARTIAL':
        return '已完成部分步骤，请查看结果和未完成项。'
    if status.endswith('SUCCESS_WITH_WARNINGS'):
        return '操作已完成，请查看回执中的警告。'
    if status in {'OUTCOME_UNKNOWN', 'TIMEOUT', 'AUDIT_FAILED', 'UNKNOWN'} or status.endswith('NEEDS_ATTENTION'):
        return '现有证据不足以确认结果，请按原操作查回。'
    if status == 'NOT_FOUND':
        return '当前没有可查的原操作回执。'
    if status == 'CANCELLED':
        return '操作已取消，请查看已产生的结果。'
    if status in IN_FLIGHT_STATUSES:
        return '操作仍在处理中，可按原操作继续查回。'
    if is_success(status):
        return '操作已完成，产物见回执。' if has_output else '操作已完成，详见回执。'
    if dispatched is False:
        return '请求未派发，请核对回执中的原因。'
    return '操作未成功，请查看回执中的原因。'


def _evidence(result):
    evidence = []
    seen = set()

    def add(label, path):
        if (isinstance(path, str) and len(path) <= 1024
                and (PureWindowsPath(path).is_absolute() or PurePosixPath(path).is_absolute())
                and path not in seen and len(evidence) < 4 and Path(path).is_file()):
            evidence.append({'label': label, 'path': path})
            seen.add(path)

    receipt = result.get('receipt') if isinstance(result.get('receipt'), dict) else result
    artifacts = result.get('effective_artifacts', receipt.get('artifacts'))
    for artifact in (artifacts if isinstance(artifacts, list) else []):
        add('产物', (artifact.get('current') or artifact.get('path')) if isinstance(artifact, dict) else artifact)
    saved_results = result.get('effective_saved_results', result.get('saved_results'))
    for saved in (saved_results if isinstance(saved_results, list) else []):
        add('已保存场景', (saved.get('path') or saved.get('save_path')) if isinstance(saved, dict) else saved)
    add('作业报告', result.get('report_path'))
    add('操作记录', result.get('audit_path'))
    add('原始结果', result.get('canonical_result_path'))
    return evidence


def with_display(result, *, fallback='查询 CGI 操作'):
    """Use recorded action/context and confirmed output paths, retaining machine fields."""
    if result.get('error_code') == 'OPERATION_KEY_SERVICE_MISMATCH':
        return result
    title = clean_label(result.get('operation_title'), 210)
    evidence = _evidence(result)
    receipt = result.get('receipt') if isinstance(result.get('receipt'), dict) else result
    api_id = result.get('api_id') or receipt.get('api_id')
    status = result['status']
    if is_success(status):
        status = result.get('business_status') or business_status(result)
    output_path = next((item['path'] for item in evidence if item['label'] in {'产物', '已保存场景'}), None)
    if (not result.get('workflow_id') and api_id in {'maya.asset.save_scene', 'blender.asset.save_scene'}
            and (not title or (output_path and is_success(status)))):
        inputs = receipt.get('input') if isinstance(receipt.get('input'), dict) else {}
        params = inputs.get('params') if isinstance(inputs.get('params'), dict) else {}
        output = receipt.get('output') if isinstance(receipt.get('output'), dict) else {}
        title = save_title(api_id, {'save_path': output_path, 'action': output.get('action') or params.get('action')})
    return {**result, 'display': {'title': title or fallback,
                                  'summary': _summary(status, result.get('dispatched'), bool(output_path)),
                                  'evidence': evidence}}
