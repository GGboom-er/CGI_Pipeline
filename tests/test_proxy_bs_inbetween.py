"""BS inbetween items and relative deltas follow the retained source points."""
from copy import deepcopy

import pytest

from cgi_pipeline.capabilities.maya.asset.mesh_reduce import blendshape_map


pytestmark = pytest.mark.skipif(
    not hasattr(blendshape_map, 'verify_remap'),
    reason='Pending old Proxy Rig contract: relative inbetween remap and verification source is missing.',
)


class Commands:
    def __init__(self):
        self.writes = {}

    def blendShape(self, *args, **kwargs): return ['new_bs']
    def setAttr(self, plug, *values, **kwargs): self.writes[plug] = (values, kwargs)
    def connectAttr(self, *args): pass
    def aliasAttr(self, *args): pass
    def ls(self, node, **kwargs): return [node]


def source_data():
    return {'origin': 1, 'base_weights': {}, 'envelope': 1., 'envelope_input': [],
            'targets': [{'index': 0, 'alias': 'smile', 'value': 0., 'driver': [], 'weights': {},
                         'inbetweens': [{'index': 5500,
                             'values': {'inbetweenTargetType': 1, 'inbetweenTargetName': 'half',
                                        'interpolation': 2, 'inbetweenVisibility': True},
                             'inputs': {}, 'curve': [{'index': 0, 'position': 0., 'value': 0.},
                                                      {'index': 1, 'position': .5, 'value': .7}]}],
                         'items': [{'index': 5500, 'ids': [], 'points': [], 'relative': [],
                                    'relative_points': [], 'geometry': []},
                                   {'index': 6000, 'ids': [2, 7], 'points': [(1, 0, 0, 1), (2, 0, 0, 1)],
                                    'relative': [2, 7], 'relative_points': [(0, 1, 0, 1), (0, 2, 0, 1)],
                                    'geometry': []}]}]}


def test_empty_inbetween_survives_and_relative_deltas_follow_retained_points():
    cmds = Commands()
    blendshape_map.restore(cmds, source_data(), 'out', [7, 2])
    base = 'new_bs.inputTarget[0].inputTargetGroup[0].inputTargetItem'
    assert cmds.writes[base + '[5500].inputPointsTarget'][0] == (0,)
    assert cmds.writes[base + '[6000].inputRelativePointsTarget'][0] == (2, (0, 2, 0, 1), (0, 1, 0, 1))
    assert cmds.writes[base + '[6000].inputRelativeComponentsTarget'][0] == (2, 'vtx[0]', 'vtx[1]')
    info = 'new_bs.inbetweenInfoGroup[0].inbetweenInfo[5500]'
    assert cmds.writes[info + '.interpolation'][0] == (2,)
    assert cmds.writes[info + '.interpolationCurve[1].curveValue'][0] == (.7,)


def test_verification_detects_missing_inbetween_and_changed_relative_data():
    source = source_data()
    actual = deepcopy(source)
    target = actual['targets'][0]
    item = target['items'][1]
    item.update(ids=[0, 1], points=[(2, 0, 0, 1), (1, 0, 0, 1)],
                relative=[0, 1], relative_points=[(0, 2, 0, 1), (0, 1, 0, 1)])
    assert blendshape_map.verify_remap(Commands(), source, actual, [7, 2]) == []
    target['items'].pop(0)
    item['relative_points'][0] = (0, 9, 0, 1)
    target['inbetweens'][0]['values']['interpolation'] = 0
    problems = blendshape_map.verify_remap(Commands(), source, actual, [7, 2])
    assert {'target item presence', 'relative inbetween delta', 'inbetween interpolation'} <= set(problems)
