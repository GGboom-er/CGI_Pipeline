"""Generated HTML previews have an explicit type and cannot expose arbitrary files."""
import json
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from cgi_pipeline.core.report_links import preview_url
from cgi_pipeline.server.http_runtime import LoopbackGuard
from cgi_pipeline.server.report_preview import report_routes


@pytest.fixture
def preview(tmp_path):
    report = tmp_path / 'projects/ysj/proxyRig/角色 A/rig_v001_report.html'
    report.parent.mkdir(parents=True)
    report.write_text('<!doctype html><title>角色 A</title><h1>对比报告</h1>', encoding='utf8')
    report.with_suffix('.json').write_text(json.dumps({
        'schema_version': 1, 'character': '角色 A', 'views': {}, 'review': {},
        'output_path': str(report.parent / 'rig_v001.ma'),
    }), encoding='utf8')
    client = TestClient(LoopbackGuard(Starlette(routes=report_routes(tmp_path))),
                        base_url='http://127.0.0.1:8000')
    url = preview_url(report, root=tmp_path)
    return tmp_path, report, client, url


def test_generated_report_is_html_and_head_works(preview):
    _, _, client, url = preview
    response = client.get(url)
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('text/html')
    assert response.headers['content-disposition'] == 'inline'
    assert '对比报告' in response.text
    policy = response.headers['content-security-policy']
    assert 'sandbox allow-scripts;' in policy and 'allow-same-origin' not in policy
    assert "connect-src 'none'" in policy
    assert client.head(url).status_code == 200


@pytest.mark.parametrize('tail', [
    'ysj/proxyRig/角色 A/rig_v001.ma',
    'ysj/proxyRig/角色 A/rig_v001_report.json',
    '..%2Fsecret_report.html',
    'C:%5Csecret_report.html',
])
def test_arbitrary_files_and_traversal_are_not_served(preview, tail):
    _, _, client, _ = preview
    assert client.get('/reports/proxy/' + tail).status_code == 404


def test_missing_or_invalid_metadata_is_not_a_report(preview):
    _, report, client, url = preview
    report.with_suffix('.json').write_text('{}', encoding='utf8')
    assert client.get(url).status_code == 404
    report.with_suffix('.json').write_text('broken', encoding='utf8')
    assert client.get(url).status_code == 404


def test_link_escape_and_foreign_browser_origins_are_refused(preview):
    root, report, client, url = preview
    assert preview_url(root / 'secret_report.html', root=root) is None
    assert preview_url(report.with_suffix('.ma'), root=root) is None
    assert client.get(url, headers={'Origin': 'https://foreign.example'}).status_code == 403
    outside = root / 'outside_report.html'
    outside.write_text('private', encoding='utf8')
    report.unlink()
    try:
        report.symlink_to(outside)
    except OSError:
        pytest.skip('symlinks unavailable on this host')
    assert client.get(url).status_code == 404
