"""Read process ownership without invoking reconciliation, reaping or DCC startup."""
import os
from pathlib import Path
import psutil

from cgi_pipeline.contracts import ApiContractError
from cgi_pipeline.core.runtime_pool import RuntimePool
from cgi_pipeline.core.runtime_state import process_state, read_identity
from cgi_pipeline.server.host_context import http_request, shared_selection


class SessionUnavailable(ApiContractError):
    code = 'SESSION_UNAVAILABLE'


class SessionBindingError(ApiContractError):
    def __init__(self, code, selection):
        super().__init__(selection['summary'])
        self.code = code
        self.selection = selection


def _eligible(row):
    return row['state'] in ('LIVE', 'PORT_LISTENING') and row.get('lifecycle') != 'workflow'


def _in_workspace(row, binding):
    return binding and row.get('workspace_id') == binding.workspace_id and row.get('project') == binding.workspace_project


def visible_sessions(rows):
    shared, binding = shared_selection()
    return [row for row in rows if _in_workspace(row, binding)] if shared else rows


def maya_selection(rows):
    """Select from the complete live Maya inventory using host-owned inputs only."""
    live = [row for row in rows if row['host'] == 'maya' and _eligible(row)]
    shared, binding = shared_selection()
    if shared:
        if not binding:
            return {'status': 'HOST_SELECTION_REQUIRED',
                    'summary': '请在宿主选择这次要用的项目和 Maya 工单，选定前不会操作场景。'}
        live = [row for row in live if _in_workspace(row, binding)]
        session, workspace, project = binding.maya_session_id or '', binding.workspace_id, binding.workspace_project
    elif http_request() is None:
        session = os.environ.get('CGI_MAYA_TARGET_SESSION_ID', '').strip()
        workspace = os.environ.get('CGI_MAYA_TARGET_WORKSPACE_ID', '').strip()
        project = os.environ.get('CGI_MAYA_TARGET_PROJECT', '').strip()
    else:
        # Process-level defaults apply only to a dedicated stdio connection.
        session = workspace = project = ''
    selector = bool(session or workspace or project)
    if not shared and (session and (workspace or project) or project and not workspace):
        matches = []
    elif session:
        matches = [row for row in live if row['session_id'] == session]
    elif workspace:
        matches = [row for row in live if row.get('workspace_id') == workspace
                   and (not project or row.get('project') == project)]
    else:
        matches = live
    if len(matches) == 1:
        row = matches[0]
        return {
            'status': 'BOUND',
            'source': ('authenticated_host' if shared else ('host_session' if session else 'host_workspace'))
                      if selector else 'unique_live_maya',
            'session_id': row['session_id'],
            **{name: row[name] for name in ('workspace_id', 'project') if row.get(name)},
        }
    candidates = [
        {**{name: row[name] for name in ('session_id', 'project', 'workspace_id') if row.get(name)},
         'label': row.get('workspace_id') or f"Maya 会话 {row.get('pid') or row['session_id']}"}
        for row in live
    ]
    if selector:
        return {'status': 'HOST_BINDING_UNAVAILABLE',
                'summary': '宿主选定的目标当前无法唯一定位。请在宿主重新选择会话或工单。',
                'candidates': candidates}
    if not live:
        return {'status': 'NO_LIVE_SESSIONS', 'summary': '未发现可用的 Maya 会话。'}
    return {
        'status': 'MULTIPLE_LIVE_SESSIONS',
        'summary': '有多个可用的 Maya 会话。请让用户在宿主选定工单或会话，选定前不能派发。',
        'binding_fields': ['host', 'project', 'workspace_id', 'session_id'],
        'candidates': candidates,
    }


def require_maya_selection(rows):
    selection = maya_selection(rows)
    if selection['status'] != 'BOUND':
        code = ('MAYA_TARGET_CONFIRMATION_REQUIRED' if selection['status'] in
                {'MULTIPLE_LIVE_SESSIONS', 'HOST_SELECTION_REQUIRED'}
                else 'MAYA_TARGET_BINDING_UNAVAILABLE')
        raise SessionBindingError(code, selection)
    return selection


def current_maya_selection():
    return require_maya_selection(inventory('maya', probe_maya=False))


def _require_maya_selection(row, rows):
    selection = require_maya_selection(rows)
    if selection['session_id'] != row['session_id']:
        raise SessionBindingError('MAYA_TARGET_BINDING_CONFLICT', {
            **selection, 'summary': '请求会话与宿主已选定的 Maya 目标不一致。',
        })


def resident_id(lease, worker_id):
    return f"resident:{lease['runtime_id']}:{lease['generation']}:{worker_id}"


def gui_id(project, workspace, session):
    return f'gui:{project}:{workspace}:{session}'


def inventory(host='all', *, foreground=True, resident=True, gui=True, include_closed=False, probe_maya=True):
    from cgi_pipeline.capabilities.pipeline.gui_session.handler import list_sessions
    from cgi_pipeline.core import workspace
    rows = []
    owners = {}
    gui_owned_pids = set()
    if resident:
        for lease in RuntimePool().status():
            if lease.get('state') == 'LOST':
                continue
            for path in (Path(lease['root']) / 'hosts').glob('*.json'):
                record = read_identity(path, lease)
                if not record or (host != 'all' and record['host'] != host):
                    continue
                state = process_state(record, lease)
                if state in ('DEAD', 'FOREIGN') and not include_closed:
                    continue
                row = dict(session_id=resident_id(lease, record['worker_id']), kind='resident',
                           host=record['host'], pid=record['pid'], created=record['create_time'], worker_id=record['worker_id'],
                           state=state, project=lease['project'], workspace_id=lease['workspace_id'],
                           runtime_id=lease['runtime_id'], generation=lease['generation'],
                           lifecycle=lease.get('lifecycle', 'resident'))
                rows.append(row)
                if state == 'LIVE':
                    owners[(row['host'], row['pid'])] = row
    if gui and host in ('all', 'maya'):
        for item in list_sessions(reconcile=False):
            if (not item.get('session_id') or
                    (not include_closed and item['state'] in ('LOST', 'EXITED', 'ERROR'))):
                continue
            maya = item.get('maya') or {}
            if item['state'] == 'PORT_LISTENING':
                gui_owned_pids.add(maya.get('pid'))
            try:
                # A generated directory name is for display. Dispatch needs the allocated ID.
                run_dir = workspace._validate_workspace_location(item['run_dir'], item['project'])
                workspace_id = workspace._read(run_dir / '.info/run_state.json')['wf_id']
                _, allocation = workspace._validate_run_identity(run_dir, workspace_id, item['project'] or None)
            except (workspace.WorkspaceError, OSError, ValueError, TypeError, KeyError):
                continue
            project = allocation['project']
            row = dict(session_id=gui_id(project, workspace_id, item['session_id']),
                       kind='gui', host='maya', pid=maya.get('pid'), created=maya.get('started_at'), port=maya.get('port'),
                       state=item['state'], project=project, workspace_id=workspace_id,
                       gui_session_id=item['session_id'])
            row.update({key: item[key] for key in ('exit_status', 'exit_code', 'shutdown_ack', 'crash_files') if key in item})
            rows.append(row)
            if row['state'] == 'PORT_LISTENING':
                owners['maya', row['pid']] = row
    if foreground:
        from cgi_pipeline.server.ports import discover_maya_ports, maya_scan_ports
        from cgi_pipeline.hosts.blender.foreground_client import discover_blender_sessions
        from cgi_pipeline.hosts.ue.foreground_client import discover_ue_sessions
        discoveries = {'maya': lambda: [{'port': p} for p in discover_maya_ports()],
                       'blender': discover_blender_sessions, 'ue': discover_ue_sessions}
        listening = {r.laddr.port: r.pid for r in psutil.net_connections(kind='tcp')
                     if r.status == psutil.CONN_LISTEN and r.pid and r.laddr.ip in
                     (('127.0.0.1', '0.0.0.0', '::', '::1') if probe_maya else ('127.0.0.1',))}
        if not probe_maya:
            # A periodic inventory can use the verified operating-system listener
            # table without opening dummy commandPort connections to every Maya.
            configured = set(maya_scan_ports())
            maya_ports = sorted(port for port in listening if port in configured)
            discoveries['maya'] = lambda: [{'port': port} for port in maya_ports]
        for dcc, discover in discoveries.items():
            if host not in ('all', dcc):
                continue
            for item in discover():
                port = item['port']
                pid = listening.get(port)
                if not pid or (item.get('pid') and item['pid'] != pid):
                    continue
                try:
                    process = psutil.Process(pid)
                    names = {'maya': {'maya.exe'}, 'blender': {'blender.exe'},
                             'ue': {'unrealeditor.exe', 'unrealeditor-cmd.exe', 'ue4editor.exe', 'ue4editor-cmd.exe'}}
                    if process.name().lower() not in names[dcc]:
                        continue
                    born = round(process.create_time() * 1000000)
                except psutil.Error:
                    continue
                owned = owners.get((dcc, pid))
                if owned:
                    owned['port'] = port
                    continue
                if dcc == 'maya' and pid in gui_owned_pids:
                    continue
                rows.append(dict(session_id=f'live:{dcc}:{pid}:{born}:{port}', kind='external',
                                 host=dcc, pid=pid, created=born / 1000000, port=port, state='LIVE'))
    return rows


def resolve(session_id, host=None, *, stopping=False, observing=False, require_binding=False):
    prefix = session_id.partition(':')[0]
    if prefix not in ('resident', 'gui', 'live'):
        raise ApiContractError('Use a session_id returned by list_sessions or start_session')
    all_maya = require_binding and host == 'maya'
    if all_maya:
        rows = inventory('maya', include_closed=stopping, probe_maya=False)
    else:
        rows = inventory(host or 'all', resident=prefix in ('resident', 'live'), gui=prefix in ('gui', 'live'),
                         foreground=prefix == 'live' or host == 'ue' or (not host and prefix == 'resident'),
                         include_closed=stopping or observing)
    shared, binding = shared_selection()
    if all_maya and shared:
        selection = require_maya_selection(rows)
        if selection['session_id'] != session_id:
            raise SessionBindingError('MAYA_TARGET_BINDING_CONFLICT', {
                **selection, 'summary': '请求会话与宿主已选定的 Maya 目标不一致。',
            })
    row = next((r for r in rows if r['session_id'] == session_id), None)
    if not row or (not (stopping or observing) and row['state'] not in ('LIVE', 'PORT_LISTENING')):
        raise SessionUnavailable('This exact session is unavailable; refresh list_sessions')
    if not observing and row.get('lifecycle') == 'workflow':
        raise ApiContractError('This session is reserved for its owning workflow')
    if shared and (row['host'] != 'maya' or not _in_workspace(row, binding)):
        raise SessionUnavailable('请在宿主选择该会话所属的工单。')
    if shared and row['host'] == 'maya' and (observing or stopping) and binding.maya_session_id not in (None, session_id):
        raise SessionUnavailable('请求会话与宿主已选定的 Maya 目标不一致。')
    if require_binding and not observing and row['host'] == 'maya' and _eligible(row):
        if not (all_maya and shared):
            _require_maya_selection(row, rows if all_maya else inventory('maya', probe_maya=False))
    return row
