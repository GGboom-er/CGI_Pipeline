from types import SimpleNamespace

import pytest

from cgi_pipeline.core import runtime_reaper
from cgi_pipeline.core.runtime_pool import RuntimePool, RuntimePoolError

MINUTE = 60.0


def slot(state='IDLE', idle_since=1000.0, **extra):
    return {'lease': dict(runtime_id='slot-1', generation='g1', project='default', workspace_id='PL1',
                          state=state, active_task='', pending={}, idle_since=idle_since,
                          updated_at=idle_since, **extra),
            'health': {'state': 'LIVE'}}


class FakeControl:
    def __init__(self, slots=(), sessions=(), release=None):
        self.slots, self.sessions = list(slots), list(sessions)
        self.released, self.blocked = [], []
        self._release = release or (lambda params: {'status': 'SUCCESS', 'released': True})
        self.pool = SimpleNamespace(mark_idle_blocked=lambda row, info: self.blocked.append(info))

    def status(self, params):
        return {'slots': self.slots, 'gui_sessions': self.sessions, 'reclaimed': []}

    def release(self, params):
        self.released.append(params)
        return self._release(params)


def test_clean_resident_is_released_only_after_timeout():
    control = FakeControl([slot(idle_since=1000.0)])
    assert runtime_reaper.sweep(control, now=1000.0 + 29 * MINUTE, timeout=30 * MINUTE) == (1, [])
    assert control.released == []
    watched, actions = runtime_reaper.sweep(control, now=1000.0 + 31 * MINUTE, timeout=30 * MINUTE)
    assert watched == 0 and control.released == [
        {'project': 'default', 'workspace_id': 'PL1', 'runtime_id': 'slot-1', 'generation': 'g1', 'discard': False}]
    assert actions[0]['idle_sec'] == 31 * 60


def test_dirty_resident_is_marked_once_and_never_discarded():
    dirty = {'status': 'BLOCKED', 'error_code': 'RUNTIME_HOST_DIRTY', 'released': False,
             'hosts': [{'host': 'maya', 'dirty': True}]}
    control = FakeControl([slot()], release=lambda params: dirty)
    watched, _ = runtime_reaper.sweep(control, now=5000.0, timeout=MINUTE)
    assert watched == 1 and control.blocked[0]['idle_since'] == 1000.0
    assert all(params['discard'] is False for params in control.released)
    control.slots = [slot(idle_release_blocked=control.blocked[0])]
    runtime_reaper.sweep(control, now=9000.0, timeout=MINUTE)
    assert len(control.released) == 1


@pytest.mark.parametrize('item', [
    slot(state='BUSY'), slot(state='DRAINING'), slot(pending_task=True), slot(lifecycle='workflow'),
    {**slot(), 'health': {'state': 'ORPHANED'}}])
def test_busy_draining_workflow_or_unhealthy_runtime_is_not_released(item):
    if item['lease'].pop('pending_task', False):
        item['lease']['pending'] = {'task': 1.0}
    control = FakeControl([item])
    assert runtime_reaper.sweep(control, now=1e9, timeout=MINUTE) == (1, [])


def test_terminal_workflow_gets_the_same_non_discarding_cleanup(monkeypatch):
    from cgi_pipeline.core import task_audit

    item = slot(lifecycle='workflow', operation_id='wf-fixture', root='fixtures', queue='fixture')
    row = item['lease']
    receipt = {'terminal': True, 'task_id': row['operation_id'], 'workspace_id': row['workspace_id'],
               'runtime': {key: row[key] for key in ('runtime_id', 'root', 'generation', 'queue', 'project', 'workspace_id')}}
    monkeypatch.setattr(task_audit, 'task_state', lambda entries: receipt)
    monkeypatch.setattr(task_audit, 'read_entries', lambda path: [])
    control = FakeControl([item])
    assert runtime_reaper.sweep(control, now=5000.0, timeout=MINUTE)[0] == 0
    assert len(control.released) == 1 and control.released[0]['discard'] is False
    receipt['runtime']['generation'] = 'other'
    assert runtime_reaper.sweep(control, now=5000.0, timeout=MINUTE) == (1, [])


def test_zero_timeout_disables_idle_release_but_keeps_watching():
    control = FakeControl([slot()], [{'session_id': 's', 'workspace_id': 'PL2', 'state': 'PORT_LISTENING',
                                      'idle_since': 0.0}])
    assert runtime_reaper.sweep(control, now=1e9, timeout=0, stop_session=pytest.fail) == (2, [])


def test_lost_slots_and_stopped_sessions_are_not_watched():
    control = FakeControl([slot(state='LOST')], [{'session_id': 's', 'state': 'EXITED'}])
    assert runtime_reaper.sweep(control, now=1e9, timeout=MINUTE) == (0, [])


def test_idle_gui_session_is_stopped_and_dirty_refusal_is_not_repeated():
    session = {'session_id': 's', 'workspace_id': 'PL2', 'state': 'PORT_LISTENING', 'idle_since': 100.0}
    stops = []
    control = FakeControl([], [session])

    def stop(item):
        stops.append(item['session_id'])
        return {'stopped': False, 'idle_release_blocked': {'idle_since': 100.0}}
    assert runtime_reaper.sweep(control, now=100.0 + 10, timeout=MINUTE, stop_session=stop) == (1, [])
    watched, actions = runtime_reaper.sweep(control, now=100.0 + 2 * MINUTE, timeout=MINUTE, stop_session=stop)
    assert stops == ['s'] and watched == 1 and actions[0]['outcome']['stopped'] is False
    control.sessions = [{**session, 'idle_release_blocked': {'idle_since': 100.0}}]
    runtime_reaper.sweep(control, now=100.0 + 9 * MINUTE, timeout=MINUTE, stop_session=stop)
    assert stops == ['s']
    control.sessions = [{**session, 'idle_since': 500.0, 'idle_release_blocked': {'idle_since': 100.0}}]
    runtime_reaper.sweep(control, now=500.0 + 2 * MINUTE, timeout=MINUTE,
                         stop_session=lambda item: stops.append('again') or {'stopped': True})
    assert stops == ['s', 'again']


def test_release_errors_are_reported_without_stopping_the_sweep():
    def busy(params):
        raise RuntimePoolError('RUNTIME_CONTROL_BUSY', 'another release')
    control = FakeControl([slot()], release=busy)
    watched, actions = runtime_reaper.sweep(control, now=1e9, timeout=MINUTE)
    assert watched == 1 and actions[0]['outcome']['error_code'] == 'RUNTIME_CONTROL_BUSY'


def test_ensure_running_skips_when_lock_is_held(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_reaper, '_lock_path', lambda: tmp_path / 'reaper.lock')
    spawned = []
    spawn = lambda command, **kwargs: spawned.append(command)
    assert runtime_reaper.ensure_running(spawn=spawn) is True
    assert spawned[0][-2:] == ['-m', 'cgi_pipeline.core.runtime_reaper']
    from filelock import FileLock
    with FileLock(str(tmp_path / 'reaper.lock'), timeout=0):
        assert runtime_reaper.ensure_running(spawn=spawn) is False
    assert len(spawned) == 1


def test_idle_since_is_set_on_start_and_on_each_idle_and_blocked_mark_clears_on_new_work(tmp_path):
    pool = RuntimePool(tmp_path / 'pool', allow_external_root=True, memory_probe=lambda: 64 * 1024 ** 3)
    lease = pool.acquire('default', 'PL1')
    identity = {key: lease[key] for key in ('runtime_id', 'generation', 'root')}
    lease = pool.set_worker_info(lease, dict(identity, pid=1, create_time=1.0, cmdline=['w']))
    first = lease['idle_since']
    lease = pool.mark_idle_blocked(lease, {'idle_since': first})
    assert lease['idle_release_blocked'] == {'idle_since': first} and lease['idle_since'] == first
    pool.reserve(lease, 'task')
    lease = pool.set_busy(lease, 'task')
    assert 'idle_release_blocked' not in lease
    lease = pool.set_idle(lease, 'task')
    assert lease['idle_since'] >= first and lease['state'] == 'IDLE'


def test_service_starts_reaper_only_for_the_canonical_pool(tmp_path):
    from cgi_pipeline.core.runtime_services import RuntimeService
    pool = RuntimePool(tmp_path / 'pool', allow_external_root=True)
    assert RuntimeService(pool).reaper() is False
