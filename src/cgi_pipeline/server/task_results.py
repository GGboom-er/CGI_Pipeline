"""Read CGI execution state and evidence without entering the dispatch path."""

import json
from pathlib import Path

from cgi_pipeline.contracts import ApiContractError, validate_receipt
from cgi_pipeline.core.audit_journal import find_audit_file, read_entries, task_state
from cgi_pipeline.core.task_status import TERMINAL_STATUSES
from cgi_pipeline.core import run_archive, storage_routes

RECEIPT_INLINE_LIMIT_BYTES = 64 * 1024


def _orphaned_admission(entries):
    if any(entry.get('dispatched') is True or entry.get('status') == 'TASK_RUNNING' for entry in entries):
        return False
    owner = next((entry['dispatch_owner'] for entry in reversed(entries) if entry.get('dispatch_owner')), None)
    if not isinstance(owner, dict) or type(owner.get('pid')) is not int or type(owner.get('create_time')) not in (int, float):
        return False
    import psutil

    try:
        process = psutil.Process(owner['pid'])
        return not process.is_running() or abs(process.create_time() - owner['create_time']) > 0.001
    except psutil.NoSuchProcess:
        return True
    except psutil.Error:
        return False


def _attach_api_receipts(result: dict, entries: list[dict], audit_path: Path, *, authoritative=False) -> None:
    """Extract business results before clipping logs, with one shared byte budget."""
    remaining = RECEIPT_INLINE_LIMIT_BYTES
    rows = []
    for index, entry in enumerate(entries):
        if authoritative and entry.get('evidence_kind') != 'foreground_api_commit':
            continue
        detail = entry.get('detail', '')
        if not isinstance(detail, (str, dict)):
            continue
        try:
            raw = json.JSONDecoder().raw_decode(detail.lstrip())[0] if isinstance(detail, str) else detail
        except (ValueError, TypeError):
            continue
        if not isinstance(raw, dict):
            continue
        nested = isinstance(raw.get('results'), list)
        if entry.get('status') == 'BATCH_RESULT' or nested:
            result['batch'] = {key: raw[key] for key in (
                'status', 'completed', 'requested', 'atomic', 'rolled_back', 'elapsed_sec'
            ) if key in raw}
        for child_index, candidate in enumerate(raw['results'] if nested else [raw]):
            try:
                receipt = validate_receipt(candidate, api_id=candidate['api_id'], api_version=candidate['api_version'])
            except (ValueError, TypeError, KeyError, ApiContractError):
                continue
            location = {'entry_index': index, **({'result_index': child_index} if nested else {})}
            size = len(json.dumps(receipt, ensure_ascii=False).encode('utf-8'))
            row = {'api_id': receipt['api_id'], 'status': receipt['status'], **location}
            if size <= remaining:
                row['receipt'] = receipt
                remaining -= size
            else:
                row['receipt_ref'] = {
                    'audit_path': str(audit_path), **location,
                    'utf8_bytes': size, 'inline_limit_bytes': RECEIPT_INLINE_LIMIT_BYTES,
                }
            rows.append(row)
    if len(rows) == 1:
        row = rows[0]
        # An earlier successful step must not replace a later transport failure.
        if row['status'] != 'SUCCESS' or result['status'] in ('SUCCESS', 'CHAIN_SUCCESS'):
            key = 'receipt' if 'receipt' in row else 'receipt_ref'
            result[key] = row[key]
            if result['status'] in ('SUCCESS', 'CHAIN_SUCCESS') and not result.get('batch'):
                result['status'] = row['status']
                result['terminal'] = row['status'] in TERMINAL_STATUSES
        else:
            result['step_receipts'] = rows
    elif rows:
        result['step_receipts'] = rows


def read_audit(task_id: str, audit_dir: Path) -> dict:
    """读取任务状态：Redis 进度 hash → Celery PROGRESS → 审计文件。"""
    from cgi_pipeline.core.task_audit import read_adoption_route, read_relocation_route
    relocation_route = read_relocation_route(task_id, audit_dir)
    if relocation_route is not None:
        from cgi_pipeline.core.workspace_relocation import recover_relocation
        return recover_relocation(task_id, relocation_route)
    route = read_adoption_route(task_id, audit_dir)
    if route is not None:
        from cgi_pipeline.core.workspace_adoption import recover_adoption
        return recover_adoption(task_id, route)
    progress_result = None
    # 1. 优先从 Redis 进度 hash 读取实时状态（新架构）
    try:
        from cgi_pipeline.core.progress import get_latest_state
        state = get_latest_state(task_id)
        if state and state.get('event_type'):
            evt = state.get('event_type', '')
            if evt not in ('workflow.done', 'workflow.error'):
                progress_result = {
                    'task_id': task_id,
                    'status': 'PROGRESS',
                    'detail': state.get('message', ''),
                    'step': state.get('step', -1),
                    'api_id': state.get('api_id', ''),
                    'timestamp': state.get('timestamp', 0),
                    'progress': state.get('progress', 0),
                    'event_type': evt,
                    **{key: state[key] for key in ('step_title', 'asset_name', 'operation_title') if state.get(key)},
                }
    except Exception:
        pass

    # 2. Celery 原生 PROGRESS 回退
    try:
        from cgi_pipeline.core.service_manager import get_celery_app
        _app = get_celery_app()
        res = _app.AsyncResult(task_id)
        if not progress_result and res.state == 'PROGRESS' and isinstance(res.info, dict):
            progress_result = {
                'task_id': task_id,
                'status': 'PROGRESS',
                'meta': res.info,
            }
    except Exception:
        pass

    audit_path = find_audit_file(task_id, audit_dir)

    if audit_path is None:
        return progress_result or {
            'task_id': task_id,
            'status': 'NOT_FOUND',
            'message': '未找到审计记录，任务可能尚未开始',
            'recovery_hint': '核对原回执的 task_id。没有找到记录不等于操作未发生，不要据此重提写入。',
        }
    entries = read_entries(audit_path)
    if not entries:
        return {'task_id': task_id, 'status': 'UNKNOWN', 'message': '审计文件为空'}
    latest = task_state(entries)
    result = {
        'task_id': task_id,
        'status': latest.get('status', 'UNKNOWN'),
        'terminal': latest['terminal'],
        'detail': latest.get('detail', ''),
        'step': latest.get('step', -1),
        'api_id': latest.get('api_id', ''),
        'timestamp': latest.get('ts', 0),
        'total_entries': len(entries),
        'entries': entries,  # 暴露全部审计条目，供调用方遍历链步骤
        'audit_path': str(audit_path),
        **({'dispatched': latest['dispatched']} if 'dispatched' in latest else {}),
    }
    for entry in entries:
        metadata = entry
        if entry.get('status') in ('MAYA_EXIT', 'BLENDER_EXIT', 'UE_EXIT'):
            try:
                report = json.loads(entry['detail'])
                if isinstance(report, dict) and report.get('host') and report.get('pid'):
                    result.setdefault('host_exits', []).append(report)
            except (ValueError, TypeError, KeyError):
                pass
        if entry.get('status') in ('WORKSPACE', 'TASK_LINK'):
            try:
                metadata = json.loads(entry['detail'])
            except (ValueError, TypeError):
                continue
        for key in ('workspace_id', 'business_task_id', 'project', 'workspace_project', 'run_dir', 'report_path', 'workspace_report_path', 'operation_dir', 'scene_session', 'runtime', 'error_code', 'error', 'error_type', 'recovery_hint',
                    'effective_parameters', 'save_requested', 'result_saved', 'saved_results', 'host_exits',
                    'operation_title', 'dispatched', 'host_command_published'):
            if key in metadata:
                result[key] = metadata[key]
    from cgi_pipeline.core import run_archive, storage_routes
    result = storage_routes.project_result(run_archive.PROJECT_ROOT, result)
    if not latest['terminal'] or latest.get('status', '').endswith(('NEEDS_ATTENTION', 'AUDIT_FAILED')):
        from cgi_pipeline.core.operation_recovery import recover_runtime_result
        canonical = recover_runtime_result(task_id, result)
        if canonical is not None:
            result = {**result, **canonical, 'task_id': task_id, 'audit_path': str(audit_path)}
            from cgi_pipeline.core.workspace_relocation import project_recovery
            return project_recovery(result)
    if progress_result and not latest['terminal'] and latest.get('status') != 'CANCEL_REQUESTED':
        return {**{key: result[key] for key in ('workspace_id', 'business_task_id', 'project', 'workspace_project', 'run_dir', 'report_path', 'workspace_report_path', 'operation_dir', 'scene_session', 'runtime',
                                              'effective_parameters', 'save_requested', 'result_saved', 'saved_results', 'operation_title') if key in result},
                **progress_result, 'audit_path': str(audit_path)}
    if not latest['terminal'] and _orphaned_admission(entries):
        return {**result, 'status': 'NEEDS_ATTENTION', 'dispatched': None,
                'error_code': 'DISPATCH_OWNER_GONE', 'error': '原派发进程已退出，暂无队列接受或执行证据。'}

    # 终态瘦身：全量审计可达数十万字符，会撑爆 MCP 调用方；只留末 3 条并截断长 detail。
    # 完整日志仍在审计文件（audit_path 随结果返回），需要全量直接读文件。
    if latest['terminal']:
        authoritative = latest.get('evidence_kind') == 'foreground_api_commit'
        _attach_api_receipts(result, entries, audit_path, authoritative=authoritative)
        if authoritative:
            result['dispatched'] = True
            result['recovery_source'] = 'foreground_host_audit'
            if 'receipt' not in result and 'receipt_ref' not in result:
                result.update(status='NEEDS_ATTENTION', dispatched=None, error_code='RECEIPT_CONTRACT_INVALID',
                              error='The original foreground receipt could not be validated.')
                return result
            for field in ('error', 'error_code', 'error_type'):
                result.pop(field, None)
                if result.get('receipt', {}).get(field):
                    result[field] = result['receipt'][field]
        def _clip(text, cap=800):
            text = text if isinstance(text, str) else str(text)
            return text if len(text) <= cap else text[:cap] + f'…[截断,共{len(text)}字符,全量见 audit_path]'
        result['detail'] = _clip(result['detail'])
        result['entries'] = [{**e, 'detail': _clip(e.get('detail', ''))} for e in entries[-3:]]
        result['audit_path'] = str(audit_path)

    # 任务到达终态时，尽量回填沙盒报告路径。成功和失败都应有报告。
    if latest['terminal']:
        for entry in reversed(entries):
            detail = entry.get('detail', '')
            if 'report_path' not in str(detail):
                continue
            try:
                raw = detail.split(' [mem=')[0] if isinstance(detail, str) and ' [mem=' in detail else detail
                inner = json.loads(raw) if isinstance(raw, str) else raw
                outputs = inner.get('output', {}) if isinstance(inner, dict) else {}
                candidates = [
                    inner.get('report_path', '') if isinstance(inner, dict) else '',
                    outputs.get('report_path', ''),
                ]
                for rp in candidates:
                    if rp and Path(rp).exists():
                        result['report_path'] = rp
                        break
                if 'report_path' in result:
                    break
            except Exception:
                pass

        if 'report_path' not in result:
            report_dir = audit_dir.parent / 'reports'
            for suffix in ('', '_chain'):
                rp = report_dir / f'{task_id}{suffix}.md'
                if rp.exists():
                    result['report_path'] = str(rp)
                    break

    from cgi_pipeline.core.workspace_relocation import project_recovery
    return storage_routes.project_result(run_archive.PROJECT_ROOT, project_recovery(result))


def query_task_result(task_id: str, audit_dir: Path, *, read, steps_for) -> dict:
    """Return a task state and its normalized API receipt when available."""
    result = read(task_id)
    from cgi_pipeline.core.workflow_runtime import attach_progress
    result = attach_progress(result)
    if result.get('recovery_source') in ('native_adoption_commit', 'native_relocation_commit'):
        return result
    if result.get('status') not in TERMINAL_STATUSES:
        return result

    steps = steps_for(task_id)
    if steps:
        result['steps'] = steps
        result['step_checklist'] = render_step_checklist(steps)

    try:
        manifest_path, manifest = _load_workflow_manifest(task_id, result, audit_dir)
    except PermissionError as exc:
        if result.get('receipt') or result.get('receipt_ref'):
            return result
        return {**result, 'status': 'NEEDS_ATTENTION', 'dispatched': None,
                'error_code': 'WORKSPACE_METADATA_UNAVAILABLE', 'error': str(exc),
                'recovery_hint': '用原任务编号调用 get_task_result 查回，避免再次提交。'}
    if manifest:
        result['workflow_id'] = manifest.get('workflow_id', '')
        result['manifest_path'] = str(manifest_path)
        outputs = manifest.get('outputs', {})
        result['outputs'] = dict(outputs) if isinstance(outputs, dict) else {}
        for key in ('effective_parameters', 'save_requested', 'result_saved', 'saved_results', 'host_exits'):
            if key in manifest.get('inputs', {}):
                result.setdefault(key, manifest['inputs'][key])
        if not result.get('report_path'):
            reports = manifest.get('reports', [])
            if isinstance(reports, list) and reports:
                result['report_path'] = str(reports[0])
        from cgi_pipeline.core.workspace_relocation import project_recovery
        result = project_recovery(result)
        post_compare = _summarize_post_compare(result.get('effective_outputs', result['outputs']))
        if post_compare:
            result['post_compare'] = post_compare
    from cgi_pipeline.core.workspace_relocation import project_recovery
    return storage_routes.project_result(run_archive.PROJECT_ROOT, project_recovery(result))


def _manifest_for_artifact(task_id: str, artifact_path: str) -> tuple[Path | None, dict]:
    from cgi_pipeline.core import workspace
    raw_path = str(artifact_path or '').strip()
    if not raw_path:
        return None, {}
    path = Path(raw_path)
    directory = path if path.is_dir() else path.parent
    checked_workspaces = set()
    for parent in (directory, *list(directory.parents)[:3]):
        run_dir = None
        if parent.name == '.info':
            run_dir = parent.parent
        elif parent.parent.name == 'operations' and parent.parent.parent.name == '.info':
            run_dir = parent.parents[2]
        elif (parent / '.info').is_dir():
            run_dir = parent
        if run_dir is not None and run_dir not in checked_workspaces:
            checked_workspaces.add(run_dir)
            selected = workspace.operation_paths(run_dir, task_id)['manifest']
            if selected.is_file():
                try:
                    manifest = workspace._read(selected)
                except PermissionError:
                    raise
                except (OSError, ValueError) as exc:
                    raise workspace.WorkspaceError('WORKSPACE_STATE_INVALID',
                                                   f'Cannot read workflow manifest: {selected}: {exc}') from exc
                if manifest.get('wf_id') != task_id:
                    raise workspace.WorkspaceError('WORKSPACE_STATE_INVALID',
                                                   f'Workflow manifest identity does not match {task_id}.')
                return selected, manifest
        # Older non-operation runs stored a bare manifest beside their artifacts.
        manifest_path = parent / 'manifest.json'
        if not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(manifest, dict) and manifest.get('wf_id') == task_id:
            return manifest_path, manifest
    return None, {}


def _load_workflow_manifest(task_id: str, result: dict, audit_dir: Path) -> tuple[Path | None, dict]:
    """Locate the existing workflow manifest from receipt/audit paths without a project-wide scan."""
    if result.get('report_path'):
        found = _manifest_for_artifact(task_id, result['report_path'])
        if found[1]:
            return found

    audit_path = Path(result.get('audit_path') or '')
    if not audit_path.is_file():
        audit_path = find_audit_file(task_id, audit_dir) or Path()
    if not audit_path.is_file():
        return None, {}
    try:
        lines = audit_path.read_text(encoding='utf-8').splitlines()
    except OSError:
        return None, {}
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        detail = entry.get('detail', '') if isinstance(entry, dict) else ''
        if not isinstance(detail, str) or ('"sandbox"' not in detail and '"report_path"' not in detail):
            continue
        try:
            detail_data = json.loads(detail.split(' [mem=')[0])
        except json.JSONDecodeError:
            continue
        if not isinstance(detail_data, dict):
            continue
        for key in ('sandbox', 'report_path'):
            if detail_data.get(key):
                found = _manifest_for_artifact(task_id, detail_data[key])
                if found[1]:
                    return found
    return None, {}


def _summarize_post_compare(outputs: dict) -> dict:
    candidates = [
        str(value)
        for key, value in outputs.items()
        if isinstance(value, str)
        and ('post_compare' in value.lower() or key == 'verify.output_path')
    ]
    for candidate in candidates:
        path = Path(candidate)
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            continue
        compare = payload.get('compare', {}) if isinstance(payload, dict) else {}
        if not isinstance(compare, dict):
            continue
        count_fields = (
            'paired', 'only_a', 'only_b', 'merge_groups', 'split_groups',
            'pairing_groups', 'target_only_dags',
        )
        counts = {
            field: len(compare.get(field, []))
            if isinstance(compare.get(field, []), (list, dict)) else 0
            for field in count_fields
        }
        actions: dict[str, int] = {}
        for group in compare.get('pairing_groups', []):
            action = group.get('action', '') if isinstance(group, dict) else ''
            if action:
                actions[action] = actions.get(action, 0) + 1
        return {
            'path': str(path),
            'schema_version': payload.get('schema_version', ''),
            'total_issues': compare.get('total_issues'),
            'labels': {'a': compare.get('label_a', ''), 'b': compare.get('label_b', '')},
            'counts': counts,
            'actions': dict(sorted(actions.items())),
        }
    return {}


def collect_workflow_steps(task_id: str, audit_dir: Path) -> list[dict]:
    """汇总工作流每步终态。跨段子链的 workflow_id 被注入成主 wf id，所有段的
    STEP_* 都写进同一个主 wf 审计文件（非独立 seg 文件）。按文件内出现顺序把
    STEP_START → STEP_<终态> 配对，拼成有序步骤清单 [{step, api_id, status}]。
    段边界天然由顺序保持，不依赖每段自 0 起的 step 索引。
    """
    steps: list[dict] = []
    audit_path = find_audit_file(task_id, audit_dir)
    if audit_path is None:
        return steps
    try:
        lines = audit_path.read_text(encoding='utf-8').strip().split('\n')
    except OSError:
        return steps
    for line in lines:
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        st = e.get('status', '')
        if not st.startswith('STEP_'):
            continue
        api_id = e.get('api_id', '')
        if st == 'STEP_START':
            steps.append({'step': len(steps) + 1, 'api_id': api_id, 'status': 'RUNNING',
                          **({'step_title': e['step_title']} if e.get('step_title') else {})})
        elif steps and steps[-1]['status'] == 'RUNNING':
            steps[-1]['status'] = st[len('STEP_'):]  # STEP_SUCCESS -> SUCCESS
        else:
            # 无配对 START 的收尾（防御）：单列一步
            steps.append({'step': len(steps) + 1, 'api_id': api_id, 'status': st[len('STEP_'):]})
    return steps


def render_step_checklist(steps: list[dict]) -> str:
    """把步骤清单渲染成人读的 ✓/✗ 文本块。"""
    if not steps:
        return ''
    _mark = {'SUCCESS': '✓'}
    lines = []
    for s in steps:
        mark = _mark.get(s['status'], '✗' if s['status'] not in ('RUNNING',) else '…')
        suffix = '' if s['status'] in ('SUCCESS', 'RUNNING') else f'  [{s["status"]}]'
        label = s.get('step_title') or s['api_id']
        lines.append(f"  {s['step']:>2}. {label:<32} {mark}{suffix}")
    return '\n'.join(lines)
