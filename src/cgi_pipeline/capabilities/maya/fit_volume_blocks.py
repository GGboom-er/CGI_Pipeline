"""Build or measure multiple anatomical blocks in a single Maya evaluation."""
import time
import json
import numpy as np
from cgi_pipeline.contracts import make_api_receipt
from .fit_volume_math import build_block, match_block, centroid, unit


class WorldVertices:
    """Keep Maya's native point array without copying unmarked vertices into Python."""
    def __init__(self, points):
        self.points = points

    def __len__(self):
        return len(self.points)

    def __getitem__(self, index):
        point = self.points[index]
        return (point.x, point.y, point.z)


def fold_center(vertices, surface, reach, marks):
    """Measure through the crease and choose the skin interval identified by the two sides."""
    import maya.api.OpenMaya as om
    rows = marks["rows"]
    if len(rows) not in (1,2) or (len(rows)==2 and set(rows[0]) & set(rows[1])):
        raise ValueError("Use one end section or two distinct crease boundaries")
    bounds = []
    for ids in rows:
        centroid(vertices,ids)  # Validate indices before reading them.
        points = np.array([vertices[i] for i in ids])
        bounds.append((points.min(0)+points.max(0))/2)
    anchor = np.mean(bounds,axis=0)
    depth_axis = np.asarray(marks["up"],dtype=float)
    if depth_axis.shape != (3,):
        raise ValueError("Expected a world-space depth direction")
    up = unit(depth_axis)
    low_mark = centroid(vertices,marks["plantar"])
    high_mark = centroid(vertices,marks["dorsal"])
    if np.dot(high_mark-low_mark,up)<=0 or set(marks["plantar"]) & set(marks["dorsal"]):
        raise ValueError("Identify distinct and ordered opposing skin sides")
    hits = surface.allIntersections(om.MFloatPoint(*(anchor-reach*up)),om.MFloatVector(*up),
                                    om.MSpace.kWorld,2*reach,False,sortHits=True)
    cuts = []
    if hits:
        for point, face in zip(hits[0],hits[2]):
            value = float(np.dot([point.x,point.y,point.z],up))
            if not cuts or abs(value-cuts[-1][0])>1e-5:
                cuts.append((value,int(face)))
    if len(cuts)<2 or len(cuts)%2:
        raise ValueError("Crease ray has no unambiguous closed skin interval")
    middle = np.dot((high_mark+low_mark)/2,up)
    intervals=[(a,b) for a,b in zip(cuts[::2],cuts[1::2]) if a[0]<middle<b[0] and b[0]-a[0]>1e-4]
    if len(intervals)!=1:
        raise ValueError("Opposing marks do not identify a closed skin interval")
    a,b=intervals[0]
    for cut,sign in ((a,-1),(b,1)):
        normal=surface.getPolygonNormal(cut[1],om.MSpace.kWorld)
        if sign*np.dot([normal.x,normal.y,normal.z],up)<=1e-6:
            raise ValueError("Tangency or inconsistent crossing normals at the marked skin")
    center=anchor+up*((a[0]+b[0])/2-np.dot(anchor,up))
    return {"center":center.tolist(),"faces":[a[1],b[1]],"depth_interval_cm":[a[0],b[0]]}


def fit_volume_blocks(params, context):
    import maya.api.OpenMaya as om
    started = time.perf_counter()
    api_id = "maya.scene.geometry.fit_volume_blocks"
    version = str(context.extras.get("_api_version") or "1.0.0")
    cmds = context.extras["cmds_module"]
    meshes = {}
    surfaces = {}
    reaches = {}
    folds = {}
    points = {}
    joints = {}

    def dag(path, kind):
        if not isinstance(path,str) or not path.startswith("|") or any(c in path for c in "*?[]"):
            raise ValueError("Use an exact full DAG path for "+kind)
        selection = om.MSelectionList()
        selection.add(path)
        node = selection.getDagPath(0)
        if node.fullPathName()!=path or cmds.nodeType(path)!=kind:
            raise ValueError("Expected exact "+kind+" path: "+path)
        return node

    def joint(path):
        if path not in joints:
            joints[path] = list(dag(path,"joint").inclusiveMatrix())
        return joints[path]

    try:
        rows = params["blocks"]
        if not isinstance(rows,list) or not 1<=len(rows)<=256:
            raise ValueError("Provide 1 to 256 named segments")
        names = [row["id"] for row in rows]
        if any(not isinstance(name,str) or not name.strip() for name in names) or len(set(names))!=len(rows):
            raise ValueError("Unique segment IDs are required")
        items = []
        for row in rows:
            try:
                path = row["mesh"]
                if path not in meshes:
                    fn = om.MFnMesh(dag(path,"mesh"))
                    if cmds.getAttr(path+".intermediateObject"):
                        raise ValueError("Use evaluated non-intermediate mesh")
                    # Keep the native array and only materialize the marked vertices.
                    meshes[path] = cmds.ls(path,uuid=True)[0]
                    points[path] = WorldVertices(fn.getPoints(om.MSpace.kWorld))
                    surfaces[path] = fn
                evidence = {}
                for end in ("proximal","distal"):
                    mark = row[end]
                    if isinstance(mark,dict):
                        key = (path,json.dumps(mark,sort_keys=True))
                        if key not in folds:
                            if path not in reaches:
                                bounds=cmds.exactWorldBoundingBox(path)
                                reaches[path]=float(np.linalg.norm(np.subtract(bounds[3:],bounds[:3])))+1
                            folds[key]=fold_center(points[path],surfaces[path],reaches[path],mark)
                        evidence[end]=folds[key]
                block = build_block(points[path],row,{k:v["center"] for k,v in evidence.items()})
                item = {"id":row["id"],"mesh":path,"mesh_uuid":meshes[path],"block":block}
                if evidence:
                    item["fold_centers"]=evidence
                if "child" in row and "joint" not in row:
                    raise ValueError("Match a child together with its joint")
                if "joint" in row:
                    child_pos = None
                    if "child" in row:
                        if row["child"].rsplit("|",1)[0]!=row["joint"]:
                            raise ValueError("Child must be an immediate child of this joint")
                        child_pos = joint(row["child"])[12:15]
                    item["match"] = match_block(block,joint(row["joint"]),child_pos)
                items.append(item)
            except (ValueError,TypeError,KeyError,RuntimeError,IndexError) as exc:
                items.append({"id":row["id"],"unresolved":str(exc)})
        failed = sum("unresolved" in row for row in items)
        output = {"items":items,"count":len(items),"resolved":len(items)-failed,"meshes_read":len(meshes)}
        status = "PARTIAL" if failed else "SUCCESS"
        return make_api_receipt(api_id,version,status,started,input_data=dict(params),output=output)
    except (KeyError,TypeError,ValueError,RuntimeError) as exc:
        return make_api_receipt(api_id,version,"ERROR",started,input_data=dict(params),
                                error_code="MAYA_VOLUME_BLOCK_INPUT",error=str(exc))
