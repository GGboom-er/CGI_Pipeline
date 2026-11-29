"""Run with Maya mayapy. Distinguish overlapping limbs on one named mesh without a GUI."""
import sys
from pathlib import Path
import maya.standalone

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"src"))

def run():
    import maya.cmds as cmds
    import maya.api.OpenMaya as om
    from cgi_pipeline.capabilities.maya.fit_volume_blocks import WorldVertices, fold_center
    bodies=[]
    for height in (0,4):
        obj=cmds.polyCube(width=2,height=2,depth=2,constructionHistory=False)[0]
        cmds.move(0,height,0,obj)
        bodies.append(obj)
    merged=cmds.polyUnite(bodies,constructionHistory=False)[0]
    shape,=cmds.listRelatives(merged,shapes=True,fullPath=True)
    sel=om.MSelectionList(); sel.add(shape)
    mesh=om.MFnMesh(sel.getDagPath(0))
    verts=WorldVertices(mesh.getPoints(om.MSpace.kWorld))
    def layer(y):
        return [i for i in range(len(verts)) if abs(verts[i][1]-y)<1e-6]
    upper=dict(rows=[layer(5)],up=[0,1,0],dorsal=layer(5),plantar=layer(3))
    cut=fold_center(verts,mesh,15,upper)
    assert abs(cut["center"][1]-4)<1e-5 and len(set(cut["faces"]))==2, cut
    for bad in (dict(upper,plantar=layer(-1)),dict(upper,up=[0,-1,0])):
        try: fold_center(verts,mesh,15,bad)
        except ValueError: pass
        else: raise AssertionError("An unoccupied gap or flipped depth direction was accepted")
    print("Passed native two-surface center, gap rejection and opposite-side rejection")

if __name__=="__main__":
    maya.standalone.initialize()
    try: run()
    finally: maya.standalone.uninitialize()
