"""NPZ input is schema-checked before materialization, without a vertex ceiling."""
import io
import struct
from types import SimpleNamespace
from zipfile import ZipFile, ZIP_DEFLATED

import numpy as np
import pytest

from cgi_pipeline.capabilities.maya import scene_data, scene_geometry_ops
from cgi_pipeline.capabilities.maya.rig.skin import weights


@pytest.fixture
def artifact(tmp_path, monkeypatch):
    monkeypatch.setattr(scene_data, 'array_path', lambda path: tmp_path / path)
    return tmp_path


def member(value):
    output = io.BytesIO()
    np.save(output, value, allow_pickle=False)
    return output.getvalue()


def archive(path, values):
    with ZipFile(path, 'w', compression=ZIP_DEFLATED) as result:
        for name, content in values:
            result.writestr(name, content)


def test_unused_member_is_never_opened_and_selected_arrays_are_owned(artifact, monkeypatch):
    archive(artifact / 'data.npz', [('points.npy', member(np.ones((3, 3)))),
                                    ('unused.npy', b'not-even-a-valid-NPY')])
    original = ZipFile.open
    opened = []
    def tracked(self, name, *args, **kwargs):
        spelling = getattr(name, 'filename', name)
        opened.append(spelling)
        assert spelling != 'unused.npy'
        return original(self, name, *args, **kwargs)
    monkeypatch.setattr(ZipFile, 'open', tracked)
    result = scene_data.load_arrays('data.npz', required_keys={'points'}, allowed_keys={'points'})
    assert set(result) == {'points'}
    assert np.array_equal(result['points'], np.ones((3, 3)))
    result['points'][0, 0] = 9  # Remains usable after archive/stream closure.
    assert opened and result['points'][0, 0] == 9


@pytest.mark.parametrize('case', ['missing', 'truncated', 'huge-shape', 'object', 'duplicate'])
def test_bad_metadata_rejects_before_np_load(artifact, monkeypatch, case):
    data = member(np.ones((2, 3)))
    records = [('points.npy', data)]
    if case == 'missing':
        records = [('other.npy', data)]
    elif case == 'truncated':
        records[0] = ('points.npy', data[:-1])
    elif case == 'huge-shape':
        header = io.BytesIO()
        np.lib.format.write_array_header_1_0(header, {'descr': '<f8', 'fortran_order': False,
                                                     'shape': (2 ** 50, 3)})
        records[0] = ('points.npy', header.getvalue() + b'0')
    elif case == 'object':
        header = io.BytesIO()
        np.lib.format.write_array_header_1_0(header, {'descr': '|O', 'fortran_order': False, 'shape': (1,)})
        records[0] = ('points.npy', header.getvalue() + b'12345678')
    else:
        records.append(('points.npy', data))
    archive(artifact / 'bad.npz', records)
    monkeypatch.setattr(np, 'load', lambda *a, **k: pytest.fail('np.load must not run before preflight passes'))
    with pytest.raises(ValueError):
        scene_data.load_arrays('bad.npz', required_keys={'points'}, allowed_keys={'points'})


def test_all_selected_headers_preflight_before_any_materialization(artifact, monkeypatch):
    archive(artifact / 'schema.npz', [('points.npy', member(np.ones((3, 3)))),
                                      ('polygon_counts.npy', member(np.array([3.0]))),
                                      ('polygon_vertices.npy', member(np.array([0, 1, 2])))])
    monkeypatch.setattr(np, 'load', lambda *a, **k: pytest.fail('consumer schema must run before np.load'))
    with pytest.raises(ValueError, match='geometry array header'):
        scene_geometry_ops.validate_geometry({'kind': 'mesh', 'name': 'triangle', 'data_path': 'schema.npz'})


def test_forged_zip_size_cannot_make_header_look_like_actual_payload(artifact, monkeypatch):
    # ZIP64 would be required for a genuine enormous payload. Use a modest
    # forged size to exercise actual byte checking without allocating it.
    header = io.BytesIO()
    np.lib.format.write_array_header_1_0(header, {'descr': '<f8', 'fortran_order': False, 'shape': (100000,)})
    archive(artifact / 'forged.npz', [('points.npy', header.getvalue() + b'12345678')])
    content = bytearray((artifact / 'forged.npz').read_bytes())
    central = content.index(b'PK\x01\x02')
    struct.pack_into('<I', content, central + 24, len(header.getvalue()) + 800000)
    (artifact / 'forged.npz').write_bytes(content)
    monkeypatch.setattr(np, 'load', lambda *a, **k: pytest.fail('forged size must reject before allocation'))
    with pytest.raises(ValueError, match='payload'):
        scene_data.load_arrays('forged.npz', required_keys={'points'}, allowed_keys={'points'})


def test_geometry_generated_npz_with_unused_boundary_edges_roundtrips(artifact):
    np.savez_compressed(artifact / 'mesh.npz', points=np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0]]),
                        polygon_counts=[3], polygon_vertices=[0, 1, 2], boundary_edges=[[0, 1]])
    result = scene_geometry_ops.validate_geometry({'kind': 'mesh', 'name': 'triangle', 'data_path': 'mesh.npz'})
    assert result['polygon_vertices'] == [0, 1, 2]
    assert 'boundary_edges' not in result


def test_skin_dimensions_reject_before_loading_or_native_write(artifact, monkeypatch):
    native = SimpleNamespace(vertex_count=2, influences=['|joint'])
    monkeypatch.setattr(weights, 'resolve', lambda *args: (None, native))
    np.savez_compressed(artifact / 'skin.npz', vertex_indices=[0, 1], influences=['|joint'],
                        weights=np.ones((999, 1)))
    monkeypatch.setattr(np, 'load', lambda *a, **k: pytest.fail('skin schema must run before np.load'))
    with pytest.raises(ValueError, match='skin array headers'):
        weights.write({'data_path': 'skin.npz'}, None)


def test_nurbs_scalar_metadata_accepts_generated_npz(artifact):
    np.savez_compressed(artifact / 'curve.npz', points=np.zeros((4, 3)), degree=3,
                        knots=[0., 0., 0., 1., 1., 1.], form='open')
    result = scene_geometry_ops.validate_geometry({'kind': 'nurbsCurve', 'name': 'curve', 'data_path': 'curve.npz'})
    assert result['degree'] == 3 and len(result['points']) == 4
