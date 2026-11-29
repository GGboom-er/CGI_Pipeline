"""Audit retention keeps receipts that capability manifests cite as verification evidence."""

import os
import time
from pathlib import Path

from cgi_pipeline.core import service_manager as sm


def _old(path: Path, days: int = 60) -> None:
    stamp = time.time() - days * 86400
    os.utime(path, (stamp, stamp))


def test_scheduled_cleanup_runs_in_background_at_most_once_a_day(monkeypatch):
    calls = []
    monkeypatch.setattr(sm, 'cleanup_old_audits', lambda *args, **kwargs: calls.append(1))
    monkeypatch.setattr(sm, '_audit_cleanup_last', 0.0)
    first = sm.schedule_audit_cleanup(now=100_000.0)
    first.join(5)
    assert sm.schedule_audit_cleanup(now=100_000.0 + 3600) is None
    later = sm.schedule_audit_cleanup(now=100_000.0 + 86_401)
    later.join(5)
    assert calls == [1, 1]


def test_mcp_execution_and_dashboard_both_trigger_the_cleanup():
    # PL360: only the dashboard's ensure_ready() ran the cleanup, so MCP calls never pruned audit/.
    package = Path(sm.__file__).resolve().parents[1]
    assert 'schedule_audit_cleanup()' in (package / 'server/tools_operations.py').read_text(encoding='utf-8')
    ensure_ready = (package / 'core/service_manager.py').read_text(encoding='utf-8').split('def ensure_ready', 1)[1]
    assert 'schedule_audit_cleanup()' in ensure_ready.split('\ndef ', 1)[0]


def _project(tmp_path: Path, manifest_text: str | None) -> Path:
    if manifest_text is not None:
        manifest = tmp_path / 'src/cgi_pipeline/capabilities/maya/demo/capability.yaml'
        manifest.parent.mkdir(parents=True)
        manifest.write_text(manifest_text, encoding='utf-8')
    audit = tmp_path / 'audit'
    for relative in ('2020-01-01/api-cited.json', '2020-01-02/api-plain.json',
                     'api-flat-cited.json', 'api-flat-old.json', 'api-flat-new.json'):
        path = audit / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{}', encoding='utf-8')
    for name in ('api-flat-cited.json', 'api-flat-old.json'):
        _old(audit / name)
    return tmp_path


def test_cited_receipts_survive_and_uncited_old_ones_go(tmp_path):
    root = _project(tmp_path, "verification: {level: live_tested, evidence: "
                              "[audit/2020-01-01/api-cited.json, audit/api-flat-cited.json]}\n")

    sm.cleanup_old_audits(project_root=root)

    audit = root / 'audit'
    assert (audit / '2020-01-01/api-cited.json').exists()
    assert not (audit / '2020-01-02').exists()
    assert (audit / 'api-flat-cited.json').exists()
    assert not (audit / 'api-flat-old.json').exists()
    assert (audit / 'api-flat-new.json').exists()


def test_unreadable_manifests_delete_nothing(tmp_path):
    root = _project(tmp_path, None)

    sm.cleanup_old_audits(project_root=root)

    audit = root / 'audit'
    assert (audit / '2020-01-02/api-plain.json').exists()
    assert (audit / 'api-flat-old.json').exists()


def test_one_unreadable_manifest_among_readable_ones_deletes_nothing(tmp_path):
    root = _project(tmp_path, "verification: {evidence: [audit/api-flat-cited.json]}\n")
    broken = root / 'src/cgi_pipeline/capabilities/maya/broken/capability.yaml'
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b'\xff\xfe not utf-8 \x80')

    sm.cleanup_old_audits(project_root=root)

    audit = root / 'audit'
    assert (audit / '2020-01-02/api-plain.json').exists()
    assert (audit / 'api-flat-old.json').exists()


def test_cited_folder_keeps_uncited_neighbours_with_or_without_slash(tmp_path):
    for citation in ('audit/2020-01-01', 'audit/2020-01-01/'):
        root = _project(tmp_path / citation.replace('/', '_'),
                        f"verification: {{evidence: [{citation}]}}\n")
        neighbour = root / 'audit/2020-01-01/api-uncited.json'
        neighbour.write_text('{}', encoding='utf-8')

        sm.cleanup_old_audits(project_root=root)

        assert (root / 'audit/2020-01-01/api-cited.json').exists()
        assert neighbour.exists(), citation
        assert not (root / 'audit/2020-01-02').exists()
