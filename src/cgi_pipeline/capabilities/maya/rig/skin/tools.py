"""One mesh/skinCluster owner for lifecycle, influences and native weight arrays.

Maya is imported only when binding an instance. Public CGI handlers keep their
receipt contracts; all mutations reuse the shared native transaction/undo owner.
"""
from __future__ import annotations

import numpy as np

from ..rig_ops_common import leaf_name, long_path, mesh as resolve_mesh
from ...scene_transaction import mutate


def resolve_skin(cmds, shape, explicit="", *, required=True):
    history = cmds.ls(cmds.listHistory(shape, pruneDagObjects=True) or [], long=True) or []
    if explicit:
        cluster = long_path(cmds, explicit)
        if cmds.nodeType(cluster) != "skinCluster" or cluster not in history:
            raise ValueError(f"skinCluster does not deform the target mesh: {cluster}")
        return cluster
    clusters = cmds.ls(history, long=True, type="skinCluster") or []
    if not clusters and not required:
        return ""
    if len(clusters) != 1:
        raise ValueError(f"Expected exactly one skinCluster on: {shape}")
    return str(clusters[0])


def output_mesh(cmds, node):
    transform, shape = resolve_mesh(cmds, node)
    if cmds.getAttr(shape + ".intermediateObject"):
        raise ValueError("Use the non-intermediate output mesh, not its Orig")
    return transform, shape


class SkinClusterTools:
    """A short-lived handle to an exact mesh and skinCluster, never a selection."""

    def __init__(self, cmds, shape, cluster):
        import maya.api.OpenMaya as om
        import maya.api.OpenMayaAnim as oma
        self.om, self.oma, self.cmds = om, oma, cmds
        self.shape, self.cluster, self.uuid = shape, cluster, ""
        self.refresh()

    @classmethod
    def from_mesh(cls, cmds, mesh, skin_cluster=""):
        _, shape = output_mesh(cmds, mesh)
        return cls(cmds, shape, resolve_skin(cmds, shape, skin_cluster))

    @staticmethod
    def default_name(mesh):
        return leaf_name(mesh.rsplit("|", 1)[-1] + "SC", "skinCluster name")

    @staticmethod
    def create(cmds, mesh, joints, *, name="", max_influences=4,
               bind_method=0, skinning_method=0, transaction=True):
        transform, shape = output_mesh(cmds, mesh)
        if resolve_skin(cmds, shape, required=False):
            raise ValueError(f"Mesh is already bound: {transform}")
        resolved = [long_path(cmds, j) for j in joints]
        if not resolved or len(set(resolved)) != len(resolved):
            raise ValueError("joints must contain unique joint influences")
        if any(cmds.nodeType(j) != "joint" for j in resolved):
            raise ValueError("every influence must be a Maya joint")
        if type(max_influences) is not int or max_influences < 1:
            raise ValueError("max_influences must be positive")
        if type(bind_method) is not int or bind_method not in (0, 1, 2):
            raise ValueError("bind_method must be 0, 1, or 2; method 3 requires geomBind")
        if type(skinning_method) is not int or skinning_method not in (0, 1, 2):
            raise ValueError("skinning_method must be 0 (linear), 1 (DQ), or 2 (blend)")
        requested = leaf_name(name or SkinClusterTools.default_name(transform), "name").lstrip(":")
        if not requested:
            raise ValueError("name must contain a node name")
        if cmds.objExists(":" + requested):
            raise ValueError(f"Requested skinCluster name already exists: {requested}")

        def create_node():
            nodes = cmds.skinCluster(*(resolved + [transform]), toSelectedBones=True,
                                     maximumInfluences=max_influences, bindMethod=bind_method,
                                     skinMethod=skinning_method, name=":" + requested) or []
            if len(nodes) != 1:
                raise RuntimeError("skinCluster did not return exactly one node")
            actual = long_path(cmds, nodes[0])
            if actual.rsplit("|", 1)[-1] != requested:
                raise RuntimeError(f"Maya changed the requested skinCluster name: {actual}")
            return actual

        cluster = mutate(cmds, "cgi_skin_bind", create_node) if transaction else create_node()
        return {"action": "bind", "mesh": transform, "shape": shape,
                "skin_cluster": cluster, "influences": resolved,
                "max_influences": max_influences, "bind_method": bind_method}

    @staticmethod
    def unbind(cmds, mesh, skin_cluster=""):
        transform, shape = output_mesh(cmds, mesh)
        cluster = resolve_skin(cmds, shape, skin_cluster)
        influences = list(cmds.skinCluster(cluster, query=True, influence=True) or [])
        mutate(cmds, "cgi_skin_unbind", lambda: cmds.skinCluster(cluster, edit=True, unbind=True))
        return {"action": "unbind", "mesh": transform, "shape": shape,
                "skin_cluster": cluster, "influences": influences}

    def refresh(self):
        if self.uuid:
            matches = self.cmds.ls(self.uuid, long=True) or []
            if len(matches) != 1:
                raise RuntimeError("The bound skinCluster no longer exists")
            self.cluster = matches[0]
        selected = self.om.MSelectionList(); selected.add(self.shape)
        self.path = selected.getDagPath(0)
        selected = self.om.MSelectionList(); selected.add(self.cluster)
        self.fn = self.oma.MFnSkinCluster(selected.getDependNode(0))
        paths = self.fn.influenceObjects()
        self.influences = [p.fullPathName() for p in paths]
        self.influence_uuids = [self.om.MFnDependencyNode(p.node()).uuid().asString() for p in paths]
        self.uuid = self.om.MFnDependencyNode(self.fn.object()).uuid().asString()
        self.vertex_count = self.om.MFnMesh(self.path).numVertices
        return self

    def component(self, vertices):
        fn = self.om.MFnSingleIndexedComponent()
        obj = fn.create(self.om.MFn.kMeshVertComponent)
        fn.addElements(vertices)
        return obj

    def read(self, vertices):
        self.refresh()
        native_vertices = sorted(vertices)
        component = self.component(native_vertices)
        values, width = self.fn.getWeights(self.path, component)
        if width != len(self.influences):
            raise RuntimeError("Native influence count changed")
        weights = np.asarray(values, dtype=np.float64).reshape((len(vertices), width)).copy()
        blend = np.asarray(self.fn.getBlendWeights(self.path, component), dtype=np.float64).copy()
        if native_vertices != list(vertices):
            positions = {vertex: index for index, vertex in enumerate(native_vertices)}
            order = [positions[vertex] for vertex in vertices]
            return weights[order], blend[order]
        return weights, blend

    def write(self, vertices, before, after, before_blend, after_blend):
        from ..maya_clean_skinweights.undoable_weights import write_weights
        for column, name in enumerate(self.influences):
            if self.cmds.objExists(name + ".liw") and self.cmds.getAttr(name + ".liw"):
                if np.any(before[:, column] != after[:, column]):
                    raise ValueError(f"Requested weights change a locked influence: {name}")
        # Maya orders a single-indexed component by vertex ID. Keep the write
        # and both undo snapshots in that same order.
        native_vertices = sorted(vertices)
        if native_vertices != list(vertices):
            positions = {vertex: index for index, vertex in enumerate(vertices)}
            order = [positions[vertex] for vertex in native_vertices]
            before, after = before[order], after[order]
            before_blend, after_blend = before_blend[order], after_blend[order]
        write_weights([{"name": self.cluster, "uuid": self.uuid,
                        "influence_uuids": self.influence_uuids,
                        "vertex_indices": native_vertices, "count": len(vertices),
                        "before": before.ravel(), "after": after.ravel(),
                        "before_blend": before_blend, "after_blend": after_blend}])

    def get_weights(self, vertices=None):
        from .weights import indices
        self.refresh()
        if self.vertex_count < 1:
            raise ValueError("The mesh has no vertices")
        selected = list(range(self.vertex_count)) if vertices is None else indices(vertices, self.vertex_count)
        return self.read(selected)

    def set_weights(self, vertices, weights, *, blend_weights=None, tolerance=0.0001):
        from .weights import indices, numbers
        self.refresh()
        selected = indices(vertices, self.vertex_count)
        before, old_blend = self.read(selected)
        values = numbers(weights, "weights")
        if type(tolerance) not in (int, float) or not np.isfinite(tolerance) or not 0 < tolerance <= 0.1:
            raise ValueError("normalization_tolerance must be finite in (0, 0.1]")
        if (values.shape != before.shape or np.any(values < 0) or np.any(values > 1)
                or np.any(np.abs(values.sum(axis=1) - 1) > tolerance)):
            raise ValueError("Complete weight rows must have matching dimensions, be in 0..1 and sum to 1")
        blend = old_blend if blend_weights is None else numbers(blend_weights, "blend_weights")
        if blend.shape != old_blend.shape or np.any(blend < 0) or np.any(blend > 1):
            raise ValueError("blend_weights must have one value in 0..1 per vertex")
        verification = {}

        def verify(_):
            actual, actual_blend = self.read(selected)
            error = float(np.max(np.abs(actual - values)))
            blend_error = float(np.max(np.abs(actual_blend - blend)))
            if error > tolerance or blend_error > tolerance:
                raise RuntimeError(f"Native array readback failed: weights={error}, blend={blend_error}")
            verification.update(max_weight_error=error, max_blend_error=blend_error)

        mutate(self.cmds, "cgi_skin_set_weights",
               lambda: self.write(selected, before, values, old_blend, blend), verify)
        return verification

    def initialize_weights(self, root, vertices=None):
        self.refresh()
        root = long_path(self.cmds, root)
        if root not in self.influences:
            raise ValueError("Initialization influence must belong to this skinCluster")
        selected = list(range(self.vertex_count)) if vertices is None else vertices
        values = np.zeros((len(selected), len(self.influences)), dtype=np.float64)
        values[:, self.influences.index(root)] = 1.0
        verification = self.set_weights(selected, values)
        return {"skin_cluster": self.cluster, "shape": self.shape, "root": root,
                "count": len(selected), "influence_count": len(self.influences),
                "verification": verification}

    def copy_weights_to(self, target_mesh, **options):
        """Copy/mirror through the existing native transfer implementation."""
        from .copy_weights import copy_operation
        self.refresh()
        return copy_operation({**options, "source_mesh": self.shape,
                               "source_skin_cluster": self.cluster,
                               "target_mesh": target_mesh}, self.cmds)

    def remove(self):
        self.refresh()
        return self.unbind(self.cmds, self.shape, self.cluster)

    def get_influences(self):
        self.refresh()
        return [{"name": n, "uuid": u, "physical_index": i,
                 "locked": bool(self.cmds.getAttr(n + ".liw"))}
                for i, (n, u) in enumerate(zip(self.influences, self.influence_uuids))]

    def _joints(self, joints):
        resolved = [long_path(self.cmds, j) for j in joints]
        if not resolved or len(set(resolved)) != len(resolved):
            raise ValueError("joints must be a nonempty unique list")
        if any(self.cmds.nodeType(j) != "joint" for j in resolved):
            raise ValueError("Influences must be joint nodes")
        return resolved

    def _verify_columns(self, names, expected, blend):
        self.refresh()
        if set(names) != set(self.influences):
            raise RuntimeError("Unexpected influence membership after edit")
        actual, actual_blend = self.read(list(range(self.vertex_count)))
        ordered = expected[:, [names.index(n) for n in self.influences]]
        roundoff = np.finfo(np.float64).eps * max(1, len(names))
        if not np.allclose(actual, ordered, atol=roundoff, rtol=0) or not np.array_equal(actual_blend, blend):
            raise RuntimeError("Influence edit changed unrequested weights or DQ blend values")

    def add_influences(self, joints):
        self.refresh(); added = self._joints(joints)
        if set(added) & set(self.influences):
            raise ValueError("Requested influence already exists")
        before, blend = self.get_weights(); names = list(self.influences)
        expected = np.column_stack((before, np.zeros((self.vertex_count, len(added)))))

        def apply():
            for joint in added:
                self.cmds.skinCluster(self.cluster, edit=True, addInfluence=joint, weight=0.0, lockWeights=False)

        try:
            mutate(self.cmds, "cgi_skin_add_influences", apply,
                   lambda _: self._verify_columns(names + added, expected, blend))
        finally:
            self.refresh()
        return self.get_influences()

    def remove_influences(self, joints, *, transfer_to=""):
        self.refresh(); removed = self._joints(joints)
        names = list(self.influences)
        if not set(removed) <= set(names) or len(removed) == len(names):
            raise ValueError("Remove only existing influences and retain at least one")
        destination = long_path(self.cmds, transfer_to) if transfer_to else ""
        if destination and (destination not in names or destination in removed):
            raise ValueError("transfer_to must be a retained influence")
        before, blend = self.get_weights(); expected = before.copy()
        columns = [names.index(n) for n in removed]
        if np.any(before[:, columns] != 0) and not destination:
            raise ValueError("Nonzero influences require explicit transfer_to")
        if destination:
            expected[:, names.index(destination)] += expected[:, columns].sum(axis=1)
        expected[:, columns] = 0
        retained = [n for n in names if n not in removed]

        def apply():
            self.set_weights(list(range(self.vertex_count)), expected, blend_weights=blend)
            for joint in removed:
                self.cmds.skinCluster(self.cluster, edit=True, removeInfluence=joint)

        try:
            mutate(self.cmds, "cgi_skin_remove_influences", apply,
                   lambda _: self._verify_columns(retained, expected[:, [names.index(n) for n in retained]], blend))
        finally:
            self.refresh()
        return self.get_influences()

    def replace_influence(self, source, target):
        self.refresh(); source, target = self._joints([source, target])
        if source not in self.influences:
            raise ValueError("Source influence does not belong to this skinCluster")

        def apply():
            if target not in self.influences:
                self.add_influences([target])
            return self.remove_influences([source], transfer_to=target)

        try:
            return mutate(self.cmds, "cgi_skin_replace_influence", apply)
        finally:
            self.refresh()

    def rename(self, name=""):
        self.refresh()
        parent = self.cmds.listRelatives(self.shape, parent=True, fullPath=True)[0]
        requested = leaf_name(name or self.default_name(parent), "name").lstrip(":")
        if not requested:
            raise ValueError("name must contain a node name")
        if self.cluster.rsplit("|", 1)[-1] == requested:
            return self.cluster
        if self.cmds.objExists(":" + requested):
            raise ValueError(f"Requested skinCluster name already exists: {requested}")

        def apply():
            renamed = self.cmds.rename(self.cluster, ":" + requested)
            if renamed.rsplit("|", 1)[-1] != requested:
                raise RuntimeError("Maya changed the requested skinCluster name")
            return renamed

        try:
            return mutate(self.cmds, "cgi_skin_rename", apply)
        finally:
            self.refresh()
