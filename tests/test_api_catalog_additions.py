"""Contract coverage for the unified session, UE, and Maya skin APIs."""

from unittest.mock import patch
import types

from cgi_pipeline.contracts import ApiContext
from cgi_pipeline.capabilities.maya.rig.skin.query_weights import handler as skin_handler
from cgi_pipeline.capabilities.maya.rig.skin import weights as skin_arrays
from skin_array_stub import ArraySkin
from cgi_pipeline.capabilities.pipeline.session.discover import handler as session_handler
from cgi_pipeline.catalog import capability_help, get_capability, list_capabilities, reload
from cgi_pipeline.capabilities.maya.rig.maya_get_hierarchy import adapter as hierarchy_adapter


def _context(api_id: str, dcc: str) -> ApiContext:
    return ApiContext.from_mapping(
        {"_api_id": api_id, "_api_version": "1.0.0"}, dcc
    )


def test_new_apis_are_discoverable_and_manifest_backed():
    reload()
    api_ids = {row["api_id"] for row in list_capabilities()}
    assert {
        "pipeline.session.discover",
        "ue.editor.python.execute",
        "ue.editor.action.invoke",
        "maya.rig.skin.query_weights",
    }.issubset(api_ids)
    assert get_capability("ue.editor.action.invoke")["executor"] == "ue"
    assert capability_help("maya.rig.skin.query_weights")["access"] == "read"


def test_hierarchy_api_reads_bounded_dag_without_placeholder():
    class FakeCmds:
        def objExists(self, node): return node == "|root"
        def ls(self, node=None, **kwargs): return ["|root"] if node == "|root" else []
        def listRelatives(self, node, **kwargs): return ["|root|child", "|root|child|shape"]
        def nodeType(self, node): return "mesh" if node.endswith("|shape") else "transform"
        def objectType(self, node, **kwargs):
            assert kwargs == {"isAType": "transform"}
            return self.nodeType(node) == "transform"
    context = ApiContext.from_mapping({
        "_api_id": "maya.rig.maya_get_hierarchy", "_api_version": "1.0.0",
    }, "maya")
    fake_maya = types.ModuleType("maya")
    fake_maya.cmds = FakeCmds()
    with patch.dict("sys.modules", {"maya": fake_maya, "maya.cmds": fake_maya.cmds}):
        receipt = hierarchy_adapter.execute(
            {"root": "|root", "depth": 1, "include_shapes": False}, context,
        )
    assert receipt["status"] == "SUCCESS"
    assert [row["path"] for row in receipt["output"]["nodes"]] == ["|root", "|root|child"]


def test_session_discovery_returns_a_stable_selected_session():
    with patch("cgi_pipeline.server.ports.discover_maya_ports", return_value=[7009]):
        receipt = session_handler.execute(
            {"dcc": "maya"}, _context("pipeline.session.discover", "pipeline")
        )

    assert receipt["status"] == "SUCCESS"
    assert receipt["output"]["selected_session"] == {
        "dcc": "maya", "port": 7009, "session_id": "maya:7009"
    }


class _FakeCmds:
    def getAttr(self, plug, **kwargs):
        if plug.endswith(".intermediateObject"): return False
        raise ValueError(plug)
    def ls(self, _value, **kwargs):
        if _value == "bodyShape":
            return ["|geo|bodyShape"]
        if isinstance(_value, list):
            return [v for v in _value if not kwargs.get("type") or self.nodeType(v) == kwargs["type"]]
        if kwargs.get("type") == "mesh":
            return ["|geo|bodyShape"]
        if kwargs.get("type") == "skinCluster":
            return ["body_skinCluster"]
        if _value in {"jointA", "jointB"}:
            return [f"|rig|{_value}"]
        if _value in {"body_skinCluster", "|rig|jointA", "|rig|jointB", "|geo", "|geo|bodyShape"}:
            return [_value]
        return []

    def nodeType(self, node):
        return "skinCluster" if node == "body_skinCluster" else "mesh" if node.endswith("bodyShape") else "transform"

    def listRelatives(self, node, **kwargs):
        return ["|geo"] if kwargs.get("parent") else ["|geo|bodyShape"]

    def listHistory(self, _shape, **_kwargs):
        return ["body_skinCluster"]

    def skinCluster(self, _cluster, **_kwargs):
        return ["jointA", "jointB"]

    def polyEvaluate(self, _shape, **_kwargs):
        return 3

    def skinPercent(self, _cluster, _component, **_kwargs):
        return [0.9, 0.1]


def test_skin_query_returns_sparse_read_only_weights(monkeypatch):
    monkeypatch.setattr(skin_arrays, "SkinClusterTools", ArraySkin)
    context = ApiContext.from_mapping(
        {
            "_api_id": "maya.rig.skin.query_weights",
            "_api_version": "1.0.0",
            "cmds_module": _FakeCmds(),
        },
        "maya",
    )
    receipt = skin_handler.execute(
        {
            "mesh": "bodyShape",
            "vertices": [1],
            "influence": "",
            "minimum_weight": 0.2,
            "max_vertices": 50,
        },
        context,
    )

    assert receipt["status"] == "SUCCESS"
    assert receipt["output"]["rows"] == [
        {"vertex": 1, "weights": {"|rig|jointA": 0.9}}
    ]
