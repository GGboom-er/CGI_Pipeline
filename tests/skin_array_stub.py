"""Array backend double for contract tests; live Maya tests use the real backend."""
import numpy as np
from cgi_pipeline.capabilities.maya.rig.skin.tools import SkinClusterTools


class ArraySkin(SkinClusterTools):
    def __init__(self, cmds, shape, cluster):
        self.cmds, self.shape, self.cluster = cmds, shape, cluster
        self.refresh()

    def refresh(self):
        self.influences = [str((self.cmds.ls(v, long=True) or [v])[0])
                           for v in self.cmds.skinCluster(self.cluster, query=True, influence=True)]
        self.vertex_count = self.cmds.polyEvaluate(self.shape, vertex=True)
        self.uuid = "stub-skin"
        return self

    def read(self, vertices):
        if hasattr(self.cmds, "weights"):
            values = [self.cmds.weights[i] for i in vertices]
            if getattr(self.cmds, "corrupt_after_write", False) and self.cmds.written:
                values = [[0.5] * len(self.influences) for _ in vertices]
        else:
            values = [self.cmds.skinPercent(self.cluster, f"{self.shape}.vtx[{i}]",
                                            query=True, value=True) for i in vertices]
        blend = getattr(self.cmds, "blend", {})
        return np.asarray(values, dtype=float), np.asarray([blend.get(i, 0.0) for i in vertices])

    def write(self, vertices, before, after, before_blend, after_blend):
        for i, row, blend in zip(vertices, after, after_blend):
            self.cmds.weights[i] = row.tolist()
            if not hasattr(self.cmds, "blend"):
                self.cmds.blend = {}
            self.cmds.blend[i] = float(blend)
        self.cmds.written = True
