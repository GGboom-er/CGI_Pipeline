"""Real temporary files exercise migrated identities without Redis or a DCC."""
import asyncio
import json
import hashlib
from pathlib import Path
import time

import pytest

from cgi_pipeline.core import run_archive, scene_files, storage_routes, workspace
from test_workspace import root

GET_RUN_DIR = run_archive.get_run_dir


def configure(root, routes):
    (root / 'storage_map.json').write_text(json.dumps({'schema_version': 1, **routes}), encoding='utf-8')


def test_registered_task_output_and_redis_hint_recover_after_old_root_is_gone(root, monkeypatch):
    target = root / 'brain/project/dev/maya/P999_example/work/cgi'
    old = root / 'removed-old-cgi/projects/default/P999'
    configure(root, {'tasks': {'P999': str(target)},
                     'migrations': [{'source': str(old), 'target': str(target)}]})
    first = {'task_id': 'api-first', 'project': 'default', 'business_task_id': 'P999'}
    workspace.start_operation(first, 'api')
    assert Path(first['run_dir']) == target
    assert GET_RUN_DIR('P999') == target
    assert workspace._validate_run_identity(old, 'P999', 'default')[0] == target
    configure(root, {'tasks': {'P999': str(target)},
                     'workspaces': [{'workspace_id': 'P999', 'project': 'default', 'path': str(target)}],
                     'migrations': [{'source': str(old), 'target': str(target)}]})
    monkeypatch.setattr(run_archive, '_cached_run_dir', lambda wid: str(old))
    assert GET_RUN_DIR('P999') == target
    second = {'task_id': 'api-second', 'project': 'default', 'workspace_id': 'P999'}
    workspace.start_operation(second, 'api')
    assert Path(second['run_dir']) == target
    assert workspace.operation_paths(target, 'api-first')['state'].is_file()
    assert workspace.operation_paths(target, 'api-second')['state'].is_file()
    assert not old.exists()
    assert scene_files.is_managed_path(target / 'candidate.ma', root)
    assert not scene_files.is_managed_path(target.parent / 'unrelated.ma', root)
    assert not scene_files.is_managed_path(target / '../unrelated.ma', root)
    with pytest.raises(workspace.WorkspaceError):
        workspace._validate_run_identity(target, 'other-id', 'default')


def test_registered_project_outputs_go_to_brain_flow_and_recover_without_cache(root):
    flow = root / 'brain/project/ysj/proxy_rig'
    configure(root, {'projects': {'ysj/proxyRig': str(flow)}})
    first = {'task_id': 'api-first', 'project': 'ysj', 'workspace_project': 'ysj/proxyRig',
             'business_task_id': 'example', 'asset_name': 'example'}
    workspace.start_operation(first, 'api')
    assert Path(first['run_dir']) == flow / 'example'
    second = {'task_id': 'api-second', 'project': 'ysj', 'workspace_project': 'ysj/proxyRig',
              'workspace_id': 'example'}
    workspace.start_operation(second, 'api')
    assert second['run_dir'] == first['run_dir']
    assert workspace._validate_run_identity(flow / 'example', 'example', None)[0] == flow / 'example'


def test_duplicate_id_across_projects_requires_original_namespace(root):
    configure(root, {'workspaces': [
        {'workspace_id': 'same', 'project': 'first', 'path': str(root / 'first')},
        {'workspace_id': 'same', 'project': 'second', 'path': str(root / 'second')},
    ]})
    with pytest.raises(ValueError, match='original storage project'):
        storage_routes.workspace_path(root, 'same', None)
    assert storage_routes.workspace_path(root, 'same', 'first') == root / 'first'


def test_original_audit_and_receipt_keep_bytes_while_display_uses_current_artifact(root, monkeypatch):
    from cgi_pipeline.contracts import make_api_receipt
    from cgi_pipeline.core import progress, service_manager
    from cgi_pipeline.core.audit_journal import append_submission
    from cgi_pipeline.server import operation_display, task_results
    old, new = root / 'old-output', root / 'brain-output'
    new.mkdir()
    output = new / 'saved.ma'
    output.write_text('// actual migrated bytes', encoding='utf-8')
    original = str(old / output.name)
    historical_audit = root / 'historical/audit'
    configure(root, {'migrations': [{'source': str(old), 'target': str(new)}],
                     'audit_roots': [str(historical_audit)]})
    receipt = make_api_receipt('maya.asset.save_scene', '1.0', 'SUCCESS', time.perf_counter(),
                               output={'saved': True}, artifacts=[original])
    audit = root / 'audit'
    path = append_submission(historical_audit, 'api-migrated', 'maya.asset.save_scene', 'fixture',
                             'SUCCESS', json.dumps(receipt),
                             metadata={'run_dir': str(old), 'saved_results': [original]})
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(progress, 'get_latest_state', lambda task: {})
    monkeypatch.setattr(service_manager, 'get_celery_app', lambda: (_ for _ in ()).throw(OSError('offline')))
    recovered = task_results.read_audit('api-migrated', audit)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert recovered['receipt']['artifacts'] == [original]
    assert recovered['saved_results'] == [original]
    assert recovered['effective_saved_results'] == [str(output)]
    assert recovered['effective_artifacts'][0]['current'] == str(output)
    assert operation_display.with_display(recovered)['display']['evidence'][0]['path'] == str(output)
    assert storage_routes.relocated_path(root, old / '../outside.ma') == old / '../outside.ma'
    current_audit = append_submission(audit, 'api-migrated', 'maya.asset.save_scene',
                                      'fixture', 'SUBMITTED')
    assert current_audit.is_relative_to(audit)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_audit_reads_prefer_active_root_then_registered_archives(root):
    from cgi_pipeline.core.audit_journal import find_audit_file, find_audit_files, read_entries, task_state

    active = root / 'audit'
    archive_a, archive_b = root / 'older/audit', root / 'newer/audit'
    configure(root, {'audit_roots': [str(archive_a), str(archive_b)]})

    def entry(directory, task, status):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f'{task}.json'
        path.write_text(json.dumps({'task_id': task, 'status': status}) + '\n', encoding='utf-8')
        return path

    running = entry(active, 'api-shared', 'RUNNING')
    entry(archive_b / '2026-11-29', 'api-shared', 'SUCCESS')
    entry(active, 'api-dated', 'SUBMITTED')
    entry(active / '2026-11-27', 'api-dated', 'RUNNING')
    newest = entry(active / '2026-11-28', 'api-dated', 'SUCCESS')
    first_archive = entry(archive_a, 'api-archive', 'SUCCESS')
    entry(archive_b / '2026-11-29', 'api-archive', 'ERROR')
    archive_only = entry(archive_b, 'api-archive-only', 'SUCCESS')

    expected = {'api-shared': running, 'api-dated': newest, 'api-archive': first_archive,
                'api-archive-only': archive_only}
    assert {task: find_audit_file(task, active) for task in expected} == expected
    assert find_audit_files(active) == expected
    assert task_state(read_entries(find_audit_file('api-shared', active))) == {
        'task_id': 'api-shared', 'status': 'RUNNING', 'terminal': False,
    }
    assert find_audit_file('api-archive', active, include_archives=False) is None


def test_migrated_operation_key_recovers_current_artifacts_without_rewriting_old_receipt(root, monkeypatch):
    from cgi_pipeline.server import operation_display, operation_keys

    original, current = root / 'archived-project', root / 'brain-project'
    current.mkdir()
    asset = current / 'saved.ma'
    asset.write_text('// recognized migrated scene', encoding='utf-8')
    original_asset = str(original / asset.name)
    configure(root, {'migrations': [{'source': str(original), 'target': str(current)}]})
    monkeypatch.setattr(operation_keys, 'REPOSITORY_ROOT', root)
    task, key = 'wf-original', 'cgi-original-key'
    operation_keys._claim(key, 'existing-fingerprint', task)
    operation_keys._store(key, {'status': 'WORKFLOW_SUCCESS', 'task_id': task, 'run_dir': str(original),
                                'artifacts': [original_asset], 'saved_results': [original_asset]})
    db = root / 'mcp-operations.sqlite3'
    before = hashlib.sha256(db.read_bytes()).hexdigest()

    async def no_resubmission(_):
        raise AssertionError('A complete keyed receipt does not need an audit lookup')

    result = asyncio.run(operation_keys.recover(key, no_resubmission))
    assert result['run_dir'] == str(current)
    assert result['original_paths']['run_dir'] == str(original)
    assert result['artifacts'] == result['saved_results'] == [original_asset]
    assert result['effective_saved_results'] == [str(asset)]
    assert operation_display.with_display(result)['display']['evidence'][0]['path'] == str(asset)
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
