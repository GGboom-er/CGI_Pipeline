from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cgi_pipeline.core import maya_delivery
from cgi_pipeline.server import tools_scoped


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    monkeypatch.setattr(maya_delivery, 'REPOSITORY_ROOT', tmp_path)
    path = tmp_path / 'projects' / 'job' / 'accepted.ma'
    path.parent.mkdir(parents=True)
    path.write_bytes(b'accepted bytes')
    return path, sha256(path.read_bytes()).hexdigest()


def scene(path, dirty):
    def file(target=None, **flags):
        if flags.get('exportAll'):
            from pathlib import Path
            Path(target).write_bytes(b'newer memory')
        return str(path) if flags.get('sceneName') else dirty
    return SimpleNamespace(file=file, ls=lambda **_: [], currentTime=lambda **_: 1)


@pytest.mark.parametrize('dirty', [False, True])
def test_accept_preserves_latest_memory(delivery, dirty):
    path, digest = delivery
    proof = maya_delivery.prepare_exit(scene(path, dirty), str(path), digest)
    assert proof['file_sha256'] == digest and path.read_bytes() == b'accepted bytes'
    assert ('recovery_path' in proof) == dirty
    if dirty:
        assert proof['recovery_sha256'] == sha256(b'newer memory').hexdigest()


def test_refuse_wrong_scene_or_changed_artifact(delivery):
    path, digest = delivery
    with pytest.raises(ValueError, match='accepted delivery open'):
        maya_delivery.prepare_exit(scene(path.parent / 'different.ma', True), str(path), digest)
    path.write_bytes(b'edited delivery')
    with pytest.raises(ValueError, match='SHA-256'):
        maya_delivery.prepare_exit(scene(path, True), str(path), digest)
    assert len(list(path.parent.glob('*recovery*'))) == 0


def test_user_owned_never_enters_teardown(delivery, monkeypatch):
    import asyncio
    path, digest = delivery
    stop = AsyncMock()
    monkeypatch.setattr(tools_scoped, 'stop_owned', stop)
    result = asyncio.run(tools_scoped.finish_maya_delivery({'kind': 'external'}, str(path), digest))
    assert result['session_disposition'] == 'external_preserved'
    stop.assert_not_called()
