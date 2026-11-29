import math
import numpy as np
import pytest
from cgi_pipeline.capabilities.maya.fit_volume_math import build_block, match_block


def test_independent_proximal_pivot_and_signed_roll():
    points = [[1,4,2],[5,4,2],[3,3,2],[3,5,2],[3,4,0],[3,4,4]]
    marks = dict(proximal=[0],distal=[1],depth=[[2],[3]],width=[[4],[5]])
    block = build_block(points,marks)
    assert block["block_center"] == [3,4,2]
    assert block["dimensions"] == [4,2,4]
    for roll in (-25,25):
        m = np.eye(4)
        a = math.radians(roll)
        m[1,:3] = [0,math.cos(a),math.sin(a)]
        m[2,:3] = [0,-math.sin(a),math.cos(a)]
        m[3,:3] = [1,4,2]
        match = match_block(block,m,[5,4,2])
        assert match["pivot_distance_cm"] == 0
        assert match["x_to_child_deg"] == 0
        assert match["roll_about_reference_x_deg"] == pytest.approx(roll)
        m[3,1] += 1
        assert match_block(block,m)["pivot_delta_world_cm"] == [0,1,0]
    with pytest.raises(ValueError):
        build_block(points,{**marks,"depth":[[1],[1]]})
    with pytest.raises(ValueError):
        build_block(points,{**marks,"distal":[-1]})

def test_branch_wall_is_checked_at_its_offset_center():
    from cgi_pipeline.capabilities.maya.section_ownership import check_segment
    names = ("IndexFinger1", "MiddleFinger1", "RingFinger1", "PinkyFinger1")
    blocks = {name: {"block_center":[2,0,2*i],"axes":np.eye(3).tolist(),"dimensions":[4,1,2]}
              for i,name in enumerate(names)}
    marks = {n:{"mesh_uuid":"skin"} for n in names}
    cells = [{"station":t,"axes":np.eye(3).tolist(),"block_center":[4*t,0,0],"dimensions":[2,1,2]}
             for t in (.25,.75)]
    assert check_segment(names[0],blocks,marks,cells,[]) == []
    cells[1]["block_center"][2] = .4
    issues = check_segment(names[0],blocks,marks,cells,[])
    assert len(issues) == 1 and issues[0]["station"] == .75
    assert "MiddleFinger1" in issues[0]["reason"]
    assert check_segment(names[0],blocks,marks,[],[])
