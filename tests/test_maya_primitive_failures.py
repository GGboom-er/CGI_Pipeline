"""Creation must retain exact identity and restore partial native operations."""
import importlib
from test_maya_asset_apis import FakeCmds, _install_fake_maya


def test_torus_uses_native_flag_names_and_rejects_existing_identity(monkeypatch):
    fake = FakeCmds()
    _install_fake_maya(fake)
    module = importlib.import_module('cgi_pipeline.capabilities.maya.asset.maya_create_primitive.maya_create_primitive')
    monkeypatch.setattr(module, 'cmds', fake)
    calls = []

    def torus(*, radius, sectionRadius, name):
        calls.append((radius, sectionRadius))
        return fake._primitive('mesh', name)

    fake.polyTorus = torus
    payload = {'parameters': {'primitive_type': 'torus', 'major_radius': 3,
                              'minor_radius': .4, 'name': 'ring'}}
    assert module.execute(payload)['status'] == 'SUCCESS'
    assert calls == [(3., .4)]
    assert module.execute(payload)['status'] == 'ERROR'
    assert len(calls) == 1


def test_parent_failure_removes_created_geometry(monkeypatch):
    fake = FakeCmds()
    _install_fake_maya(fake)
    module = importlib.import_module('cgi_pipeline.capabilities.maya.asset.maya_create_primitive.maya_create_primitive')
    monkeypatch.setattr(module, 'cmds', fake)
    before = set(fake.nodes)

    def fail(*_args):
        raise RuntimeError('parent failed')

    fake.parent = fail
    assert module.execute({'parameters': {'name': 'orphan', 'parent': '|root'}})['status'] == 'ERROR'
    assert set(fake.nodes) == before
