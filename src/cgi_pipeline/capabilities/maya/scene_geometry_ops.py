"""Exact mesh/NURBS creation and full-array geometry inspection, independent of rigs."""
from __future__ import annotations

import time
import operator
import numpy as np

from .scene_batch import _cmds, _receipt
from .scene_core import _long
from .scene_data import load_arrays, save_arrays
from .scene_transaction import mutate


def _shape(cmds, node, *, allow_intermediate=False):
    path = _long(cmds, node)
    if cmds.nodeType(path) in {"transform", "joint"}:
        candidates = cmds.listRelatives(path, shapes=True, noIntermediate=True, fullPath=True) or []
        candidates = [p for p in candidates if cmds.nodeType(p) in {"mesh", "nurbsCurve", "nurbsSurface"}]
        if len(candidates) != 1:
            raise ValueError("Expected one non-intermediate geometry shape; provide its exact path")
        path = candidates[0]
    if cmds.nodeType(path) not in {"mesh", "nurbsCurve", "nurbsSurface"}:
        raise ValueError("Geometry must be a mesh, NURBS curve, or NURBS surface")
    if cmds.getAttr(path + ".intermediateObject") and not allow_intermediate:
        raise ValueError("Intermediate shape requires an explicit shape path and allow_intermediate=true")
    return path


def inspect(params, context):
    def run():
        import maya.api.OpenMaya as om
        cmds = _cmds(context)
        shape = _shape(cmds, params["node"], allow_intermediate=params.get("allow_intermediate", False))
        selected = om.MSelectionList(); selected.add(shape); path = selected.getDagPath(0)
        kind = cmds.nodeType(shape)
        space_name = params.get("space", "world")
        if space_name not in {"world", "object"}:
            raise ValueError("space must be world or object")
        space = om.MSpace.kWorld if space_name == "world" else om.MSpace.kObject
        data = {}
        if kind == "mesh":
            fn = om.MFnMesh(path)
            points = fn.getPoints(space)
            if params.get("topology", False):
                counts, vertices = fn.getVertices()
                data.update(polygon_counts=np.asarray(counts, dtype=np.int32),
                            polygon_vertices=np.asarray(vertices, dtype=np.int32))
            if params.get("boundary_edges", False):
                iterator = om.MItMeshEdge(path); edges = []
                while not iterator.isDone():
                    if iterator.onBoundary():
                        edges.append([iterator.vertexId(0), iterator.vertexId(1)])
                    iterator.next()
                data["boundary_edges"] = np.asarray(edges, dtype=np.int32).reshape((-1, 2))
            summary = {"vertex_count": fn.numVertices, "polygon_count": fn.numPolygons}
        elif kind == "nurbsCurve":
            fn = om.MFnNurbsCurve(path); points = fn.cvPositions(space)
            form = 'open' if fn.form == fn.kOpen else ('closed' if fn.form == fn.kClosed else 'periodic')
            data.update(knots=np.asarray(fn.knots()), degree=fn.degree, form=form)
            summary = {"degree": fn.degree, "cv_count": fn.numCVs, "form": fn.form,
                       "arc_length": fn.length(), "arc_length_space": 'object'}
        else:
            fn = om.MFnNurbsSurface(path); points = fn.cvPositions(space)
            data.update(knots_u=np.asarray(fn.knotsInU()), knots_v=np.asarray(fn.knotsInV()),
                        degree_u=fn.degreeInU, degree_v=fn.degreeInV,
                        cv_count_u=fn.numCVsInU, cv_count_v=fn.numCVsInV,
                        form_u='open' if fn.formInU == fn.kOpen else ('closed' if fn.formInU == fn.kClosed else 'periodic'),
                        form_v='open' if fn.formInV == fn.kOpen else ('closed' if fn.formInV == fn.kClosed else 'periodic'))
            summary = {"degree_u": fn.degreeInU, "degree_v": fn.degreeInV,
                       "cv_count_u": fn.numCVsInU, "cv_count_v": fn.numCVsInV}
        rational = kind != 'mesh' and any(p.w != 1. for p in points)
        data["points"] = np.asarray([[p.x, p.y, p.z, p.w] if rational else [p.x, p.y, p.z] for p in points])
        if not np.isfinite(data["points"]).all():
            raise RuntimeError("Geometry returned nonfinite points")
        result = {"shape": shape, "kind": kind, "space": space_name,
                  "intermediate": bool(cmds.getAttr(shape + ".intermediateObject")),
                  "coordinate_unit": "centimeter", "truncated": False, **summary}
        if params.get("output_path"):
            result["data_path"] = save_arrays(params["output_path"], data)
        else:
            result["data"] = {key: value.tolist() for key, value in data.items()}
        return result
    return _receipt(context, "maya.scene.geometry.inspect", time.perf_counter(), params, run)


def validate_geometry(params):
    kind = params["kind"]
    if kind not in {"mesh", "nurbsCurve", "nurbsSurface"}:
        raise ValueError("kind must be mesh, nurbsCurve, or nurbsSurface")
    name = params["name"]
    if not isinstance(name, str) or not name or any(c in name for c in "|*?[]"):
        raise ValueError("name must be an exact nonempty leaf")
    if bool(params.get("data_path")) == bool(params.get("data")):
        raise ValueError("Supply exactly one of data or data_path")
    required = {'points'}
    optional = set()
    if kind == 'mesh':
        required.update(('polygon_counts', 'polygon_vertices'))
    elif kind == 'nurbsCurve':
        required.update(('degree', 'knots'))
        optional.add('form')
    else:
        required.update(('degree_u', 'degree_v', 'cv_count_u', 'cv_count_v', 'knots_u', 'knots_v'))
        optional.update(('form_u', 'form_v'))

    def preflight(headers):
        point_shape = headers['points']['shape']
        if (len(point_shape) != 2 or point_shape[0] < 1
                or point_shape[1] not in ((3,) if kind == 'mesh' else (3, 4))
                or headers['points']['dtype'].kind not in 'iuf'):
            raise ValueError('points must be a nonempty numeric N by 3/4 array')
        for key, header in headers.items():
            if key == 'points':
                continue
            shape, dtype = header['shape'], header['dtype']
            if key.startswith('form'):
                valid = shape == () and dtype.kind in 'US'
            elif key.startswith(('degree', 'cv_count')):
                valid = shape == () and dtype.kind in 'iu'
            else:
                valid = len(shape) == 1 and dtype.kind in ('iu' if key.startswith('polygon_') else 'iuf')
            if not valid:
                raise ValueError('Invalid geometry array header: ' + key)

    data = (load_arrays(params['data_path'], required_keys=required,
                        allowed_keys=required | optional, validate_headers=preflight)
            if params.get('data_path') else params['data'])
    points = np.asarray(data["points"], dtype=np.float64)
    if points.ndim != 2 or points.shape[1] not in (3, 4) or not len(points) or not np.isfinite(points).all():
        raise ValueError("points must be a nonempty finite N by 3/4 array")
    prepared = {"kind": kind, "name": name, "points": points.tolist()}
    if kind == "mesh":
        if points.shape[1] != 3:
            raise ValueError("Mesh points must have three coordinates")
        counts = np.asarray(data["polygon_counts"]); vertices = np.asarray(data["polygon_vertices"])
        if (counts.ndim != 1 or vertices.ndim != 1 or counts.dtype.kind not in "iu"
                or vertices.dtype.kind not in "iu" or np.any(counts < 3)
                or counts.sum() != len(vertices) or np.any(vertices < 0) or np.any(vertices >= len(points))):
            raise ValueError("Mesh polygon topology is inconsistent")
        prepared.update(polygon_counts=counts.tolist(), polygon_vertices=vertices.tolist())
    else:
        dims = [("", "degree", "cv_count")] if kind == "nurbsCurve" else [
            ("_u", "degree_u", "cv_count_u"), ("_v", "degree_v", "cv_count_v")]
        product = 1
        for suffix, degree_key, count_key in dims:
            if str(data.get('form' + suffix, 'open')) != 'open':
                raise ValueError('Exact creation currently supports open NURBS forms only')
            raw_degree = np.asarray(data[degree_key])
            raw_count = np.asarray(len(points) if not suffix else data[count_key])
            if raw_degree.ndim or raw_count.ndim or raw_degree.dtype.kind not in 'iu' or raw_count.dtype.kind not in 'iu':
                raise ValueError('NURBS degree and CV count must be integer scalars')
            degree, count = operator.index(raw_degree), operator.index(raw_count)
            if not 1 <= degree <= 7 or count <= degree:
                raise ValueError("NURBS degrees and CV counts are inconsistent")
            knots = np.asarray(data["knots" + suffix], dtype=np.float64)
            if (knots.shape != (count + degree - 1,) or not np.isfinite(knots).all()
                    or np.any(np.diff(knots) < 0) or knots[-1] <= knots[0]):
                raise ValueError("NURBS knot vector length/order is inconsistent with degree and CV count")
            prepared.update({degree_key: degree, count_key: count, "knots" + suffix: knots.tolist()})
            product *= count
        if product != len(points):
            raise ValueError("Surface CV count product must equal points length")
    return prepared


def verify_created(shape, record):
    import maya.api.OpenMaya as om
    selection = om.MSelectionList(); selection.add(shape); path = selection.getDagPath(0)
    kind = record['kind']
    if kind == 'mesh':
        fn = om.MFnMesh(path); points = fn.getPoints(om.MSpace.kObject)
        counts, vertices = fn.getVertices()
        if not (np.array_equal(counts, record['polygon_counts']) and
                np.array_equal(vertices, record['polygon_vertices'])):
            raise RuntimeError('Created mesh topology differs from the request')
    else:
        fn = om.MFnNurbsCurve(path) if kind == 'nurbsCurve' else om.MFnNurbsSurface(path)
        points = fn.cvPositions(om.MSpace.kObject)
        if kind == 'nurbsCurve':
            valid = fn.degree == record['degree'] and np.array_equal(fn.knots(), record['knots'])
        else:
            valid = (fn.degreeInU == record['degree_u'] and fn.degreeInV == record['degree_v']
                     and fn.numCVsInU == record['cv_count_u'] and fn.numCVsInV == record['cv_count_v']
                     and np.array_equal(fn.knotsInU(), record['knots_u'])
                     and np.array_equal(fn.knotsInV(), record['knots_v']))
        if not valid:
            raise RuntimeError('Created NURBS degrees, CV layout or knots differ from the request')
    width = len(record['points'][0])
    actual = np.array([[p.x, p.y, p.z, p.w][:width] for p in points])
    expected = np.asarray(record['points'])
    if actual.shape != expected.shape or not np.allclose(
            actual, expected, atol=1e-6, rtol=1e-7 if kind == 'mesh' else 0):
        raise RuntimeError('Created geometry point/CV array readback differs from the request')


def create(params, context):
    def run():
        from .rig.maya_clean_skinweights.undoable_weights import create_geometry
        cmds = _cmds(context); record = validate_geometry(params)
        if cmds.objExists(record["name"]):
            raise ValueError("Requested geometry name already exists")
        record["parent"] = _long(cmds, params["parent"]) if params.get("parent") else ""
        def apply():
            create_geometry(record)
            return _long(cmds, record["name"])
        verified = {}
        def verify(created):
            verified["shape"] = _shape(cmds, created)
            verify_created(verified['shape'], record)
        created = mutate(cmds, "cgi_geometry_create", apply, verify)
        shape = verified["shape"]
        return {"transform": _long(cmds, created), "shape": shape, "kind": record["kind"],
                "point_count": len(record["points"])}
    return _receipt(context, "maya.scene.geometry.create", time.perf_counter(), params, run)


def command_class(om):
    """One undoable creation command; every shape has an owned transform."""
    class CreateGeometry(om.MPxCommand):
        def __init__(self):
            super().__init__()

        def isUndoable(self):
            return True

        @staticmethod
        def creator():
            return CreateGeometry()

        def doIt(self, args):
            from .rig.maya_clean_skinweights.undoable_weights import _exchange
            record = _exchange().pop(args.asString(0)); parent = om.MObject.kNullObj
            if record["parent"]:
                selected = om.MSelectionList(); selected.add(record["parent"])
                parent = selected.getDependNode(0)
            node = om.MFnTransform().create(parent)
            try:
                om.MFnDependencyNode(node).setName(record["name"])
                pts = om.MPointArray(record["points"])
                if record["kind"] == "mesh":
                    shape = om.MFnMesh().create(pts, record["polygon_counts"], record["polygon_vertices"], parent=node)
                elif record["kind"] == "nurbsCurve":
                    shape = om.MFnNurbsCurve().create(pts, record["knots"], record["degree"],
                        om.MFnNurbsCurve.kOpen, False, len(record["points"][0]) == 4, parent=node)
                else:
                    shape = om.MFnNurbsSurface().create(pts, record["knots_u"], record["knots_v"],
                        record["degree_u"], record["degree_v"], om.MFnNurbsSurface.kOpen,
                        om.MFnNurbsSurface.kOpen, len(record["points"][0]) == 4, parent=node)
                om.MFnDependencyNode(shape).setName(record["name"] + "Shape")
            except Exception as exc:
                record["native_error"] = f"{type(exc).__name__}: {exc}"
                rollback = om.MDagModifier(); rollback.deleteNode(node); rollback.doIt()
                raise
            self.node = node
            self.modifier = None
            self.setResult(om.MDagPath.getAPathTo(node).fullPathName())

        def undoIt(self):
            if self.modifier is None:
                self.modifier = om.MDagModifier()
                self.modifier.deleteNode(self.node)
            self.modifier.doIt()

        def redoIt(self):
            self.modifier.undoIt()
    return CreateGeometry
