"""Exact texture-path repair for committed relocated Maya ASCII members."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import time
from contextlib import ExitStack
from pathlib import Path

from cgi_pipeline.contracts import make_api_receipt
from cgi_pipeline.core import workspace
from cgi_pipeline.core.workspace_adoption_evidence import digest_file, local_chain, read_sealed
from cgi_pipeline.core.workspace_relocation import verify_relocation_commit
from cgi_pipeline.core.workspace_relocation_evidence import (
    _root, _terminal_records, _foreground_clear, workspace_fence, _exclusive, _durable,
)
from cgi_pipeline.core import workspace_activity_probe as probe
from cgi_pipeline.core.workspace_activity import validate_activity

API_ID, VERSION = 'pipeline.workspace.relink', '1.0.0'
FTN = re.compile(rb'^\s*setAttr "\.ftn" -type "string" "([^"\r\n]*)";')


def refuse(message):
    raise workspace.WorkspaceError('WORKSPACE_RELINK_INVALID', message)


def _relative(value):
    if not isinstance(value, str) or not value:
        refuse('A nonempty canonical relative member is required.')
    path = Path(value)
    if (path.is_absolute() or path.drive or '..' in path.parts
            or path.as_posix() != value or path.parts[0] == '.info'):
        refuse('Repair members cannot escape their committed workspace or enter metadata.')
    return path


def _scan(path, replacements, output=None):
    remaining = {item['line']: item for item in replacements}
    if len(remaining) != len(replacements):
        refuse('Duplicate texture attribute line.')
    before, after = hashlib.sha256(), hashlib.sha256()
    with path.open('rb') as stream:
        for number, original in enumerate(stream, 1):
            before.update(original)
            value = original
            if number in remaining:
                item = remaining.pop(number)
                match = FTN.match(original)
                if match is None or match[1] != item['old'].encode('utf-8'):
                    refuse('The sealed file-node texture attribute changed.')
                value = original[:match.start(1)] + item['new'].encode('utf-8') + original[match.end(1):]
            after.update(value)
            if output is not None:
                output.write(value)
    if remaining:
        refuse('A sealed texture attribute line is absent.')
    return before.hexdigest(), after.hexdigest()


def validate_relink_manifest(maintenance, business, relative, digest):
    """Read-only shared validator; Hook authorization remains a separate owner."""
    maintenance = Path(maintenance).resolve()
    native = workspace._read(maintenance / '.info/run_state.json')
    workspace.verify_workspace_identity(maintenance, maintenance.name, native['project'], business)
    manifest = read_sealed(maintenance, relative, digest)
    if (set(manifest) != {'schema_version', 'kind', 'maintenance_business_task_id', 'files'}
            or type(manifest.get('schema_version')) is not int or manifest['schema_version'] != 1
            or manifest.get('kind') != 'cgi_workspace_texture_relink'
            or manifest.get('maintenance_business_task_id') != business
            or not isinstance(manifest.get('files'), list) or not manifest['files']):
        refuse('Unsupported repair manifest or maintenance identity.')
    proofs, seen, files = {}, set(), []
    for row in manifest['files']:
        if not isinstance(row, dict) or set(row) != {'relocation_task_id', 'receipt_manifest_relpath',
                'receipt_manifest_sha256', 'path', 'sha256', 'replacements'}:
            refuse('Unsupported repair member schema.')
        op = row['relocation_task_id']
        key = (op, row['receipt_manifest_relpath'], row['receipt_manifest_sha256'])
        if key not in proofs:
            proof = verify_relocation_commit(maintenance, *key)
            if Path(proof['source_root']).exists():
                refuse('The former workspace was recreated; preserve it for review.')
            if proof['maintenance_business_task_id'] != business:
                refuse('The relocation belongs to another maintenance owner.')
            proofs[key] = proof
        proof = proofs[key]
        target = Path(proof['target_root'])
        member = _relative(row['path'])
        path = target / member
        local_chain(path)
        if path.suffix.lower() != '.ma' or not path.is_file() or path in seen:
            refuse('Only distinct committed Maya ASCII files can be repaired.')
        seen.add(path)
        args = proof['receipt']['input']['params']
        original = read_sealed(maintenance, args['manifest_relpath'], args['manifest_sha256'])
        entry = next((x for x in original['source_entries'] if x['path'] == row['path']), None)
        if not entry or entry.get('kind') != 'file' or entry.get('sha256') != row['sha256']:
            refuse('The file is not an unchanged sealed member of this relocation.')
        old_root = str(Path(proof['source_root'])).replace('\\', '/').rstrip('/')
        new_root = str(target).replace('\\', '/').rstrip('/')
        replacements = row.get('replacements')
        if not isinstance(replacements, list) or not replacements:
            refuse('Explicit texture replacements are required.')
        for item in replacements:
            if (not isinstance(item, dict) or set(item) != {'line', 'old', 'new'}
                    or type(item.get('line')) is not int or item['line'] < 1
                    or not isinstance(item.get('old'), str) or not isinstance(item.get('new'), str)):
                refuse('Invalid texture replacement.')
            old, new = item['old'], item['new']
            if (any(c in old + new for c in ('"', '\r', '\n', '\\'))
                    or not old.casefold().startswith(old_root.casefold() + '/')
                    or new != new_root + old[len(old_root):]):
                refuse('Only the exact old root to committed current root can change.')
            texture = Path(new)
            if not texture.is_file():
                refuse('The exact corresponding texture is missing.')
            local_chain(texture)
            if not texture.resolve().is_relative_to(target) or not texture.is_file():
                refuse('The exact corresponding texture must exist inside the current workspace.')
        before, after = _scan(path, replacements)
        if before != row['sha256']:
            refuse('The source scene SHA256 changed; no overwrite is authorized.')
        files.append(dict(path=path, member=row['path'], before=before, after=after,
                          replacements=replacements, binding=proof['binding']))
    return dict(files=files, proofs=list(proofs.values()))


def _idle(root, project, business):
    known = _terminal_records(root)
    ownership = probe.read_runtime_ownership(known)
    config = probe.broker_configuration(ownership['expected_nodes'])
    snapshot = probe.collect_activity_snapshot(project, business, root, known_task_ids=known)
    validate_activity(snapshot, project, business, root, ownership, config)
    if any(x.get('project') == project and x.get('workspace_id') == business
           for x in ownership['expected_nodes']):
        refuse('A target runtime still owns this workspace; release it through its lifecycle first.')


def _copy_exclusive(source, destination):
    local_chain(destination.parent)
    with source.open('rb') as src, destination.open('xb') as dst:
        shutil.copyfileobj(src, dst)
        dst.flush()
        os.fsync(dst.fileno())


def relink_paths(params, context, *, checkpoint=None):
    started = time.perf_counter()
    op = context.extras.get('task_id', '')
    workspace._validate_id(op)
    business = context.extras.get('business_task_id', '')
    namespace = workspace.workspace_project({'project': context.project, **context.extras})
    maintenance = workspace._resolve(context.extras.get('workspace_id', ''), namespace, business)
    if business != maintenance.name:
        refuse('A stable maintenance task workspace is required.')
    if params['mode'] not in ('preview', 'apply'):
        refuse('Use preview or apply.')
    checked = validate_relink_manifest(maintenance, business, params['manifest_relpath'], params['manifest_sha256'])
    summary = dict(files=len(checked['files']), replacements=sum(len(x['replacements']) for x in checked['files']),
                   manifest_sha256=params['manifest_sha256'])
    if params['mode'] == 'preview':
        return make_api_receipt(API_ID, VERSION, 'SUCCESS', started,
            input_data={'params': params}, output=dict(preview=True, **summary))
    journal_path = maintenance / '.info' / (op + '_relink.json')
    if journal_path.exists():
        refuse('This operation already has a journal; recover its original ID instead of replaying.')
    folder = maintenance / 'work/relink' / op
    folder.mkdir(parents=True, exist_ok=False)
    journal = dict(schema_version=1, task_id=op, kind='cgi_workspace_texture_relink_result',
                   phase='PREPARED', manifest_relpath=params['manifest_relpath'],
                   file_count=summary['files'], replacements=summary['replacements'],
                   manifest_sha256=summary['manifest_sha256'], files=[])
    _exclusive(journal_path, journal)
    published, temporaries = [], []
    try:
        with ExitStack() as locks:
            targets = sorted({(x['binding']['project'], x['binding']['business_task_id']) for x in checked['files']})
            for project, target_business in targets:
                locks.enter_context(workspace_fence(project, target_business))
                _idle(_root(project, target_business), project, target_business)
            roots = tuple(Path(p[k]) for p in checked['proofs'] for k in ('source_root', 'target_root'))
            _foreground_clear(roots, op, context.project, maintenance=maintenance)
            # Re-read after ownership checks: neither a Hook approval nor preview leases file contents.
            checked = validate_relink_manifest(maintenance, business, params['manifest_relpath'], params['manifest_sha256'])
            for index, item in enumerate(checked['files']):
                path = item['path']
                backup = folder / f'{index:03d}_{path.name}'
                _copy_exclusive(path, backup)
                if digest_file(backup) != item['before']:
                    refuse('Backup differs from the approved original.')
                temporary = path.with_name('.' + path.name + '.' + op + '.relink.tmp')
                with temporary.open('xb') as stream:
                    temporaries.append(temporary)
                    before, after = _scan(path, item['replacements'], stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                if (before, after) != (item['before'], item['after']):
                    refuse('The source changed while preparing its repaired copy.')
                shutil.copystat(path, temporary)
                record = dict(path=str(path), before=item['before'], after=after,
                              backup_relpath=backup.relative_to(maintenance).as_posix(),
                              replacements=len(item['replacements']), published=False)
                journal['files'].append(record)
                _durable(journal_path, journal)
                if checkpoint:
                    checkpoint('before_publish', index, path)
                if digest_file(path) != item['before']:
                    refuse('The scene changed before atomic publication.')
                os.replace(temporary, path)
                published.append(record)
                record['published'] = True
                _durable(journal_path, journal)
                if checkpoint:
                    checkpoint('published', index, path)
            journal['phase'] = 'COMMITTED'
            _durable(journal_path, journal)
    except Exception as error:
        problems = []
        try:
            with ExitStack() as locks:
                for project, target_business in targets:
                    locks.enter_context(workspace_fence(project, target_business))
                for record in reversed(published):
                    path = Path(record['path'])
                    backup = maintenance / record['backup_relpath']
                    if digest_file(path) != record['after'] or digest_file(backup) != record['before']:
                        problems.append(str(path))
                        continue
                    temporary = path.with_name('.' + path.name + '.' + op + '.rollback.tmp')
                    _copy_exclusive(backup, temporary)
                    os.replace(temporary, path)
                    record['rolled_back'] = True
        except Exception as rollback_error:
            problems.extend(r['path'] for r in published if not r.get('rolled_back'))
            journal['rollback_error'] = str(rollback_error)
        journal.update(phase='NEEDS_ATTENTION' if problems else 'ROLLED_BACK', error=str(error), conflicts=problems)
        _durable(journal_path, journal)
        return make_api_receipt(API_ID, VERSION, 'NEEDS_ATTENTION' if problems else 'ERROR', started,
            input_data={'params': params}, output=dict(journal_relpath=journal_path.relative_to(maintenance).as_posix(),
                rolled_back=not problems, conflicts=problems), error_code='WORKSPACE_RELINK_FAILED', error=str(error))
    finally:
        for temporary in temporaries:
            if temporary.exists():
                temporary.unlink()
    return make_api_receipt(API_ID, VERSION, 'SUCCESS', started, input_data={'params': params},
        output=dict(journal_relpath=journal_path.relative_to(maintenance).as_posix(),
                    journal_sha256=digest_file(journal_path), **summary), artifacts=[str(journal_path)])
