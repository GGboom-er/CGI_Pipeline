"""Real relocation proofs, exact byte edits, rejected drift and safe rollback."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from cgi_pipeline.contracts import ApiContext
from cgi_pipeline.core import workspace, workspace_relink as repair, workspace_relocation as move
from cgi_pipeline.core.workspace_relocation_evidence import canonical
from cgi_pipeline.core.workspace_adoption_evidence import digest_file
from test_workspace import root
from test_workspace_relocation import relocation_case, seal


@pytest.fixture
def case(relocation_case, monkeypatch):
    c = relocation_case
    old_texture = c.source / 'sourceimages/color.png'
    old_texture.parent.mkdir()
    old_texture.write_bytes(b'texture')
    original = b'//Maya ASCII\r\ncreateNode mesh -n "body";\r\nsetAttr ".vt[0]" 1 2 3;\r\n'
    original += ('setAttr ".ftn" -type "string" "' + old_texture.as_posix() + '";\r\n').encode()
    source = c.source / 'scene.ma'
    source.write_bytes(original)
    (c.source / 'scene2.ma').write_bytes(original)
    seal(c)
    committed = move.relocate_workspace(c.params, c.context)
    output = committed['output']
    scene = c.target / 'scene.ma'
    row = dict(relocation_task_id=output['relocation_task_id'],
        receipt_manifest_relpath=output['receipt_manifest_relpath'],
        receipt_manifest_sha256=output['receipt_manifest_sha256'], path='scene.ma',
        sha256=digest_file(scene), replacements=[dict(line=4, old=old_texture.as_posix(),
            new=(c.target / 'sourceimages/color.png').as_posix())])
    manifest = dict(schema_version=1, kind='cgi_workspace_texture_relink',
                    maintenance_business_task_id='MAINT', files=[row])
    path = c.maintenance / 'repair.json'
    path.write_bytes(canonical(manifest))
    params = dict(mode='apply', manifest_relpath='repair.json', manifest_sha256=digest_file(path))
    context = ApiContext.from_mapping(dict(project='default', task_id='api-relink',
        workspace_id='MAINT', business_task_id='MAINT'), 'pipeline')
    monkeypatch.setattr(repair, '_idle', lambda *args: None)
    monkeypatch.setattr(repair, '_foreground_clear', lambda *args, **kwargs: [])
    return SimpleNamespace(**{**vars(c), 'manifest': manifest, 'repair_params': params,
                             'repair_context': context, 'scene': scene, 'original': original})


def reseal(c):
    path = c.maintenance / 'repair.json'
    path.write_bytes(canonical(c.manifest))
    c.repair_params['manifest_sha256'] = digest_file(path)


def test_preview_does_not_edit_or_create_backup(case):
    c = case
    result = repair.relink_paths({**c.repair_params, 'mode': 'preview'}, c.repair_context)
    assert result['status'] == 'SUCCESS' and result['output']['preview']
    assert c.scene.read_bytes() == c.original
    assert not (c.maintenance / 'work/relink').exists()


def test_apply_preserves_every_other_byte_and_original_backup(case):
    c = case
    expected = c.original.replace(c.manifest['files'][0]['replacements'][0]['old'].encode(),
                                  c.manifest['files'][0]['replacements'][0]['new'].encode())
    result = repair.relink_paths(c.repair_params, c.repair_context)
    assert result['status'] == 'SUCCESS'
    assert c.scene.read_bytes() == expected
    journal = workspace._read(c.maintenance / result['output']['journal_relpath'])
    assert journal['phase'] == 'COMMITTED'
    assert (c.maintenance / journal['files'][0]['backup_relpath']).read_bytes() == c.original
    # Repair never rewrites the original relocation proof or the task identity.
    assert move.verify_relocation_commit(c.maintenance, 'api-relocate',
        journal_path(c), c.manifest['files'][0]['receipt_manifest_sha256'])
    with pytest.raises(workspace.WorkspaceError):
        repair.relink_paths(c.repair_params, c.repair_context)


def journal_path(c):
    return c.manifest['files'][0]['receipt_manifest_relpath']


@pytest.mark.parametrize('mutation', ['escape', 'metadata', 'wrong_hash', 'arbitrary_root',
    'missing_texture', 'duplicate_line', 'wrong_attribute', 'bad_proof', 'unsealed_member'])
def test_unsafe_or_changed_scope_is_rejected_before_scene_write(case, mutation):
    c = case
    row = c.manifest['files'][0]
    if mutation == 'escape':
        row['path'] = '../escape.ma'
    elif mutation == 'metadata':
        row['path'] = '.info/scene.ma'
    elif mutation == 'wrong_hash':
        row['sha256'] = '0' * 64
    elif mutation == 'arbitrary_root':
        row['replacements'][0]['new'] = str(c.maintenance / 'random.png')
    elif mutation == 'missing_texture':
        (c.target / 'sourceimages/color.png').unlink()
    elif mutation == 'duplicate_line':
        row['replacements'].append(deepcopy(row['replacements'][0]))
    elif mutation == 'wrong_attribute':
        row['replacements'][0]['line'] = 3
    elif mutation == 'bad_proof':
        row['receipt_manifest_sha256'] = '0' * 64
    elif mutation == 'unsealed_member':
        row['path'] = 'other.ma'
        (c.target / 'other.ma').write_bytes(c.original)
    reseal(c)
    with pytest.raises((workspace.WorkspaceError, ValueError)):
        repair.relink_paths(c.repair_params, c.repair_context)
    assert c.scene.read_bytes() == c.original


def test_scene_drift_is_not_overwritten(case):
    c = case
    c.scene.write_bytes(c.original + b'// external change\n')
    with pytest.raises(workspace.WorkspaceError):
        repair.relink_paths(c.repair_params, c.repair_context)
    assert c.scene.read_bytes().endswith(b'// external change\n')


def test_failure_after_publish_restores_original_and_keeps_backup(case):
    c = case
    def stop(phase, index, path):
        if phase == 'published':
            raise RuntimeError('injected failure')
    result = repair.relink_paths(c.repair_params, c.repair_context, checkpoint=stop)
    assert result['status'] == 'ERROR' and result['output']['rolled_back']
    assert c.scene.read_bytes() == c.original


def test_concurrent_external_change_is_preserved_during_rollback(case):
    c = case
    def change(phase, index, path):
        if phase == 'published':
            path.write_bytes(b'external writer')
            raise RuntimeError('injected conflict')
    result = repair.relink_paths(c.repair_params, c.repair_context, checkpoint=change)
    assert result['status'] == 'NEEDS_ATTENTION' and not result['output']['rolled_back']
    assert c.scene.read_bytes() == b'external writer'


def test_preexisting_temporary_is_not_deleted(case):
    c = case
    temp = c.scene.with_name('.scene.ma.api-relink.relink.tmp')
    temp.write_bytes(b'preexisting')
    result = repair.relink_paths(c.repair_params, c.repair_context)
    assert result['status'] == 'ERROR'
    assert temp.read_bytes() == b'preexisting' and c.scene.read_bytes() == c.original


def test_second_file_failure_rolls_back_both_published_files(case):
    c = case
    other = deepcopy(c.manifest['files'][0])
    other['path'] = 'scene2.ma'
    c.manifest['files'].append(other)
    reseal(c)
    def stop(phase, index, path):
        if phase == 'published' and index == 1:
            raise RuntimeError('second-file failure')
    result = repair.relink_paths(c.repair_params, c.repair_context, checkpoint=stop)
    assert result['status'] == 'ERROR' and result['output']['rolled_back']
    assert c.scene.read_bytes() == c.original
    assert (c.target / 'scene2.ma').read_bytes() == c.original


def test_change_immediately_before_publish_is_not_overwritten(case):
    c = case
    def stop(phase, index, path):
        if phase == 'before_publish':
            path.write_bytes(b'external before publication')
    result = repair.relink_paths(c.repair_params, c.repair_context, checkpoint=stop)
    assert result['status'] == 'ERROR'
    assert c.scene.read_bytes() == b'external before publication'
