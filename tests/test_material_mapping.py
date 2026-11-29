import sys
from types import SimpleNamespace

import pytest


def test_retired_rig_preview_bake_cannot_create_a_texture(tmp_path):
    from cgi_pipeline.capabilities.blender.asset.blender_extract_materials.viewport_bake import bake

    with pytest.raises(RuntimeError, match='绑定阶段禁止生成贴图'):
        bake(directory=tmp_path)
    assert not list(tmp_path.iterdir())


def test_preview_graph_captures_invert_with_linked_factor():
    from cgi_pipeline.capabilities.blender.asset.blender_extract_materials.color_graph import capture

    factor_source = SimpleNamespace(type='SEPARATE_COLOR', mode='RGB', name='factor', as_pointer=lambda: 1)
    factor_source.inputs = {'Color': SimpleNamespace(links=[], default_value=(0.1, 0.25, 0.9, 1.0))}
    factor = SimpleNamespace(name='Factor', enabled=True, links=[SimpleNamespace(
        from_node=factor_source, from_socket=SimpleNamespace(name='Green'))])
    color = SimpleNamespace(name='Color', enabled=True, links=[], default_value=(0.2, 0.6, 0.9, 1.0))

    class Inputs(list):
        def __getitem__(self, name):
            return next(sock for sock in self if sock.name == name)

    invert = SimpleNamespace(type='INVERT', name='invert', as_pointer=lambda: 2, inputs=Inputs([factor, color]))
    root = SimpleNamespace(links=[SimpleNamespace(from_node=invert, from_socket=SimpleNamespace(name='Color'))])

    graph = capture(root, (), material_module)

    assert graph['root'] == {'ref': '0', 'output': 'Color'}
    assert graph['nodes']['0']['Color'] == [0.2, 0.6, 0.9]
    assert graph['nodes']['0']['Fac'] == {'ref': '1', 'output': 'Green'}
    assert graph['nodes']['1']['kind'] == 'SEPARATE_COLOR'


def test_geometry_material_preview_uses_color_carrier_without_compiling_procedurals(monkeypatch):
    from cgi_pipeline.capabilities.blender.asset.blender_extract_materials import color_graph

    def constant(value):
        return SimpleNamespace(links=[], is_linked=False, default_value=value)

    def linked(node, value):
        link = SimpleNamespace(from_node=node, from_socket=SimpleNamespace(name='Color'))
        return SimpleNamespace(links=[link], is_linked=True, default_value=value)

    noise = SimpleNamespace(type='TEX_NOISE', inputs=[])
    invert = SimpleNamespace(type='INVERT', inputs={'Color': constant((0.8, 0.1, 0.3, 1.0)),
                                                 'Fac': linked(noise, 1.0)})
    for name, socket in invert.inputs.items():
        socket.name = name
    base = linked(invert, (0.8, 0.8, 0.8, 1.0))
    shader = SimpleNamespace(type='BSDF_PRINCIPLED', inputs={'Base Color': base,
        'Alpha': linked(noise, 1.0), 'Emission Color': base, 'Emission Strength': constant(0.05)})
    surface = linked(shader, None)
    material = SimpleNamespace(use_nodes=True, name='card')
    monkeypatch.setattr(material_module, '_shader_inputs', lambda _: iter([(surface, [(shader, ())])]))

    def forbidden_capture(*args):
        pytest.fail('The procedural preview called the full graph compiler')

    monkeypatch.setattr(color_graph, 'capture', forbidden_capture)
    color, alpha, emission = material_module._preview_appearance(material)
    assert color == {'type': 'solid', 'value': [0.8, 0.1, 0.3, 1.0],
                     'approximation': 'node_value', 'color_space': 'linear_srgb'}
    assert material_module._output_color(color)['color_space'] == 'linear_srgb'
    assert alpha == {'type': 'value', 'value': 1.0, 'approximation': 'socket_default'}
    assert emission is None


@pytest.fixture(autouse=True)
def unsaved_blender_host(monkeypatch):
    """Plain Python has no bpy: stand in for an unsaved .blend, so origin-directory fallback finds nothing."""
    if "bpy" not in sys.modules:
        monkeypatch.setitem(sys.modules, "bpy", SimpleNamespace(
            data=SimpleNamespace(filepath=""), path=SimpleNamespace(abspath=lambda path: path)))

@pytest.mark.parametrize("path", ["X:/Project/a.png", "Y:/work/S/a.png", "//server/share/a.png"])
def test_non_s_texture_policy_leaves_other_roots_unchanged(path):
    assert material_module._x_path_for_s_texture(path) is None


def _s_texture_info(monkeypatch, source, existing, tiled=False):
    import sys
    monkeypatch.setitem(sys.modules, "bpy", SimpleNamespace(
        path=SimpleNamespace(abspath=lambda path: path)))
    monkeypatch.setattr(material_module.os.path, "isfile",
                        lambda path: str(path).replace("\\", "/") in existing)
    monkeypatch.setattr(material_module, "_is_1k_image",lambda path: True)
    image = SimpleNamespace(filepath=source, filepath_from_user=lambda: source)
    details = {}
    path = material_module._get_image_path(image, details)
    return {"type": "texture", "path": path, "is_udim": tiled,
            "udim_tiles": [1001, 1002] if tiled else [], **details}


def test_s_drive_prefers_exact_x_even_when_s_exists(monkeypatch):
    source = "S:/Project/ysj/sourceimages/chr/a/color.png"
    target = "X:" + source[2:]
    info = _s_texture_info(monkeypatch, source, {source, target})
    assert info["path"] == target and info["remapped_from"] == source
    assert material_module._output_color(info)["path"] == target


def test_s_drive_missing_x_skips_texture_even_when_s_exists(monkeypatch):
    source = "S:/Project/ysj/sourceimages/chr/a/color.png"
    info = _s_texture_info(monkeypatch, source, {source})
    missing = []
    output = material_module._output_color(info, missing=missing)
    assert output["type"] == "solid" and "path" not in output
    assert output["approximation"] == "missing_x_texture"
    assert missing[0]["source_path"] == source
    assert missing[0]["template_path"] == "X:" + source[2:]


def test_s_drive_missing_x_alpha_skips_without_reading_s(monkeypatch):
    source = "s:/Project/ysj/sourceimages/chr/a/alpha.png"
    info = _s_texture_info(monkeypatch, source, {source})
    missing = []
    output = material_module._output_alpha(info, missing=missing)
    assert output["type"] == "value" and output["value"] == 1.0
    assert "path" not in output and len(missing) == 1


def test_s_drive_udim_checks_each_x_tile_without_origin_fallback(monkeypatch):
    source = "S:/Project/ysj/sourceimages/chr/a/color.<UDIM>.png"
    x_tile = "X:/Project/ysj/sourceimages/chr/a/color.1001.png"
    s_tile = "S:/Project/ysj/sourceimages/chr/a/color.1002.png"
    info = _s_texture_info(monkeypatch, source, {x_tile, s_tile}, tiled=True)
    def forbidden_origin_search():
        raise AssertionError("S-to-X must not search another origin or use S")
    monkeypatch.setattr(material_module, "_find_origin_dir", forbidden_origin_search)
    assert material_module._output_color(info, 1001)["path"] == x_tile
    missing = []
    assert material_module._output_color(info, 1002, missing)["type"] == "solid"
    assert missing[0]["template_path"].startswith("X:/")

from cgi_pipeline.capabilities.blender.asset.blender_extract_materials import blender_extract_materials as material_module
from cgi_pipeline.capabilities.blender.asset.blender_extract_materials.blender_extract_materials import (
    MISSING_TILE_COLOR,
    NO_MATERIAL_COLOR,
    _extract_material_alpha,
    _extract_material_color,
    _material_requires_tiles,
    _no_material_reason_text,
    _output_alpha,
    _output_color,
)


def _color_set(path, tiles):
    return {
        "type": "texture",
        "path": path,
        "is_udim": True,
        "udim_tiles": tiles,
    }


def _socket(name, default=None, source=None, source_socket="Color"):
    links = []
    if source is not None:
        links.append(
            SimpleNamespace(
                from_node=source,
                from_socket=SimpleNamespace(name=source_socket),
            )
        )
    return SimpleNamespace(name=name, links=links, default_value=default)


def _image_node(path, source="FILE", tiles=None):
    image = SimpleNamespace(
        filepath=path,
        source=source,
        tiles=[SimpleNamespace(number=tile) for tile in (tiles or [])],
    )
    return SimpleNamespace(type="TEX_IMAGE", image=image, inputs=[])


def _material(shader_inputs):
    shader = SimpleNamespace(type="BSDF_PRINCIPLED", inputs=shader_inputs)
    surface = _socket("Surface", source=shader, source_socket="BSDF")
    output = SimpleNamespace(type="OUTPUT_MATERIAL", inputs={"Surface": surface})
    return SimpleNamespace(
        use_nodes=True,
        node_tree=SimpleNamespace(nodes=[output]),
    )


def test_unlinked_base_color_uses_assigned_material_without_uv():
    color = [0.22, 0.41, 0.67, 1.0]
    material = _material({"Base Color": _socket("Base Color", color)})
    assert _extract_material_color(material) == {"type": "solid", "value": color}


def test_no_surface_uses_only_this_materials_display_color():
    mat = SimpleNamespace(use_nodes=True, node_tree=SimpleNamespace(nodes=[]),
                          diffuse_color=[0.1, 0.7, 0.3, 1.0])
    assert _extract_material_color(mat) == {"type": "solid", "value": mat.diffuse_color,
                                           "approximation": "material_display_color"}


def test_color_ramp_evaluates_the_connected_factor():
    value = SimpleNamespace(type="VALUE")
    factor = _socket("Fac", source=value)
    factor.links[0].from_socket.default_value = 0.25
    ramp = SimpleNamespace(type="VALTORGB", inputs={"Fac":factor},
                           color_ramp=SimpleNamespace(evaluate=lambda fac: (fac, 1-fac, 0.3, 1)))
    material = _material({"Base Color": _socket("Base Color", source=ramp)})
    assert _extract_material_color(material) == {"type":"solid", "value":[0.25, 0.75, 0.3, 1],
                                                 "approximation":"node_value"}


@pytest.mark.parametrize("channel", ["color", "alpha"])
def test_missing_regular_texture_warns_and_keeps_face_assignment(tmp_path, channel):
    info = {"type": "texture", "path": str(tmp_path / "absent.png"), "is_udim": False}
    warnings = []
    out = (_output_color if channel == "color" else _output_alpha)(info, missing=warnings)
    assert out["approximation"] == "missing_texture"
    assert warnings[0]["template_path"] == (tmp_path / "absent.png").as_posix() and warnings[0]["tile"] is None


def test_linked_emission_color_wins_over_unlinked_base_color(monkeypatch):
    image = _image_node("eyeslight1.png")
    material = _material({
        "Base Color": _socket("Base Color", [1.0, 1.0, 1.0, 1.0]),
        "Emission Color": _socket("Emission Color", source=image),
        "Alpha": _socket("Alpha", 1.0),
    })
    monkeypatch.setattr(material_module, "_get_image_path", lambda item, details=None: item.filepath)

    color = _extract_material_color(material)

    assert color["type"] == "texture"
    assert color["path"] == "eyeslight1.png"
    assert color["approximation"] == "direct"


def test_alpha_uses_primary_existing_image_for_multi_image_graph(monkeypatch):
    main = _image_node("eyeslight1.png")
    secondary = _image_node("eyeslight2.png")
    mix = SimpleNamespace(
        type="MIX",
        inputs=[
            _socket("A", source=main),
            _socket("B", source=secondary),
        ],
    )
    material = _material({
        "Base Color": _socket("Base Color", [0.8, 0.8, 0.8, 1.0]),
        "Alpha": _socket("Alpha", source=mix, source_socket="Result"),
    })
    monkeypatch.setattr(material_module, "_get_image_path", lambda item, details=None: item.filepath)

    alpha = _extract_material_alpha(material)

    assert alpha == {
        "type": "texture",
        "path": "eyeslight1.png",
        "channel": "luminance",
        "is_udim": False,
        "udim_tiles": [],
        "approximation": "primary_image",
        "source_image_count": 2,
    }


def test_alpha_unsupported_graph_falls_back_to_opaque_socket_default():
    ramp = SimpleNamespace(
        type="VALTORGB",
        inputs=[],
        color_ramp=SimpleNamespace(
            elements=[SimpleNamespace(color=[0.0, 0.0, 0.0, 1.0])]
        ),
    )
    material = _material({
        "Base Color": _socket("Base Color", [0.9, 0.3, 0.5, 1.0]),
        "Alpha": _socket("Alpha", 1.0, source=ramp, source_socket="Color"),
    })

    assert _extract_material_alpha(material) == {
        "type": "value",
        "value": 1.0,
        "approximation": "socket_default",
    }


def test_only_udim_inputs_require_face_tile_analysis():
    direct = {"type": "texture", "path": "eye.png", "is_udim": False}
    tiled = _color_set("body.<UDIM>.tif", [1001, 1002])
    solid = {"type": "solid", "value": [0.2, 0.3, 0.4, 1.0]}
    opaque = {"type": "value", "value": 1.0}

    assert not _material_requires_tiles(direct, opaque)
    assert _material_requires_tiles(solid, tiled)


def test_undeclared_udim_tile_degrades_to_missing_color(tmp_path):
    """UV 落在贴图套未声明的象限：降级为醒目纯色，并登记降级项。"""
    tile_1001 = tmp_path / "hair_Color.1001.png"
    tile_1001.write_bytes(b"")
    color_info = _color_set(str(tile_1001), [1001, 1002])

    missing = []
    color = _output_color(color_info, 1011, missing)

    assert color["type"] == "solid"
    assert color["value"] == list(MISSING_TILE_COLOR)
    assert color["approximation"] == "missing_udim_tile"
    assert len(missing) == 1
    assert missing[0]["tile"] == 1011
    assert missing[0]["declared_tiles"] == [1001, 1002]


def test_declared_udim_tile_without_file_on_disk_degrades(tmp_path):
    """声明了该 tile 但磁盘上没有对应文件：同样降级，不中止整链。"""
    tile_1001 = tmp_path / "hair_Color.1001.png"
    tile_1001.write_bytes(b"")
    color_info = _color_set(str(tile_1001), [1001, 1002])

    missing = []
    color = _output_color(color_info, 1002, missing)

    assert color["type"] == "solid"
    assert color["approximation"] == "missing_udim_tile"
    assert missing[0]["tile"] == 1002


def _write_image(path, size=1024):
    from PIL import Image
    Image.new('RGB',(size,size)).save(path)


def test_existing_udim_tile_still_resolves_to_texture(tmp_path):
    """正常路径不受降级影响：文件在磁盘上就仍然输出 texture。"""
    for tile in (1001, 1002):
        _write_image(tmp_path / f"hair_Color.{tile}.png")
    color_info = _color_set(str(tmp_path / "hair_Color.1001.png"), [1001, 1002])

    missing = []
    color = _output_color(color_info, 1002, missing)

    assert color["type"] == "texture"
    assert color["path"].endswith("hair_Color.1002.png")
    assert missing == []


def test_no_material_and_missing_tile_colors_are_distinct():
    """无材质件用中性灰，缺贴图用红色——两类降级在视口里必须可区分。"""
    assert NO_MATERIAL_COLOR != MISSING_TILE_COLOR
    assert NO_MATERIAL_COLOR == (0.5, 0.5, 0.5)
    assert MISSING_TILE_COLOR == (1.0, 0.0, 0.0)


def test_no_material_reason_text_distinguishes_no_slot_from_empty_slot():
    """slot 数=1 不能报成'无材质 slot'——两种成因文案必须自洽。"""
    no_slot = _no_material_reason_text({"slot_count": 0, "reason": "no_slot"})
    empty_slot = _no_material_reason_text({"slot_count": 1, "reason": "empty_slot"})

    assert no_slot == "无材质 slot（slot 数=0）"
    assert "slot 为空" in empty_slot
    assert "slot 数=1" in empty_slot
    assert no_slot != empty_slot


def test_missing_udim_alpha_degrades_to_opaque(tmp_path):
    alpha_info = dict(_color_set(str(tmp_path / "hair_A.1001.png"), [1001]))
    alpha_info["channel"] = "luminance"

    missing = []
    alpha = _output_alpha(alpha_info, 1011, missing)

    assert alpha == {
        "type": "value",
        "value": 1.0,
        "approximation": "missing_udim_tile",
    }
    assert missing[0]["label"] == "Alpha"


def test_udim_mask_and_regular_overlay_resolve_independently(tmp_path):
    base = tmp_path / "body.1002.png"
    overlay = tmp_path / "zangji.jpg"
    for file in (base, overlay):
        _write_image(file)
    graph = {"type": "graph", "root": {"ref":"mix", "output":"Result"}, "nodes":{
        "base":{"kind":"TEX_IMAGE", "texture":_color_set(str(tmp_path / "body.<UDIM>.png"), [1002])},
        "mask":{"kind":"TEX_IMAGE", "texture":_color_set(str(tmp_path / "mask.<UDIM>.png"), [1002])},
        "overlay":{"kind":"TEX_IMAGE", "texture":{"type":"texture","path":str(overlay)}},
        "mix":{"kind":"MIX", "mode":"SOFT_LIGHT", "fac":0.375},
    }}
    assert _material_requires_tiles(graph, {})
    missing = []
    nodes = _output_color(graph, 1002, missing)["nodes"]
    assert nodes["base"]["texture"]["path"] == base.as_posix()
    assert nodes["overlay"]["texture"]["path"] == overlay.as_posix()
    assert nodes["mask"]["texture"]["approximation"] == "missing_udim_tile"
    assert nodes["mix"] == graph["nodes"]["mix"] and len(missing) == 1
    assert graph["nodes"]["mask"]["texture"]["type"] == "texture"


def test_preview_follows_base_past_grade_mask_and_dirt(monkeypatch):
    base = _image_node("body.color.1001.png")
    mask = _image_node("body.metal.1001.png")
    dirt = _image_node("zangji.jpg")
    grade = SimpleNamespace(type="HUE_SAT", inputs={
        "Saturation":_socket("Saturation", source=mask), "Color":_socket("Color",source=base)})
    mix = SimpleNamespace(type="MIX", blend_type="SOFT_LIGHT", inputs=[
        _socket("Factor",0.64), _socket("A",source=grade), _socket("B",source=dirt)])
    mat = _material({"Base Color":_socket("Base Color",source=mix)})
    monkeypatch.setattr(material_module,"_get_image_path",lambda image, details: image.filepath)
    assert _extract_material_color(mat)["path"] == base.image.filepath


def test_preview_prefers_matching_1k_for_each_tile(tmp_path):
    master = tmp_path / "texMaster"
    low = tmp_path / "texMaster_1k"
    master.mkdir()
    low.mkdir()
    _write_image(low / "base.1001.png")
    _write_image(master / "base.1001.png", 2048)
    _write_image(master / "base.1002.png", 2048)
    _write_image(low / "another.1002.png")
    tiles = _color_set(str(master / "base.<UDIM>.png"), [1001, 1002, 1003])
    assert _output_color(tiles, 1001)["path"] == (low / "base.1001.png").as_posix()
    assert _output_color(tiles, 1002)["path"] == (master / "base.1002.png").as_posix()
    missing = []
    assert _output_color(tiles, 1003, missing)["value"] == [1, 0, 0]
    assert missing[0]["tile"] == 1003


def test_missing_1k_reference_resolves_to_master_for_alpha(tmp_path):
    master = tmp_path / "texMaster"
    master.mkdir()
    original = master / "alpha.png"
    _write_image(original, 2048)
    info = {"type": "texture", "path": str(tmp_path / "texMaster_1k" / original.name)}
    assert _output_alpha(info)["path"] == original.as_posix()


def test_uv_master_reference_uses_original_udim(tmp_path):
    master = tmp_path / "uvMaster"
    master.mkdir()
    original = master / "body.1001.png"
    _write_image(original, 2048)
    tiles = _color_set(str(original), [1001])
    assert _output_color(tiles, 1001)["path"] == original.as_posix()


def test_maya_preview_keeps_numbered_files_separate(monkeypatch):
    import runpy
    from pathlib import Path
    from unittest.mock import MagicMock

    cmds = MagicMock()
    monkeypatch.setitem(sys.modules, "maya", SimpleNamespace(cmds=cmds))
    monkeypatch.setitem(sys.modules, "maya.cmds", cmds)
    script = Path(material_module.__file__).parents[3] / "maya/asset/maya_apply_materials/maya_apply_materials.py"
    api = runpy.run_path(str(script))
    records = {}
    for tile in (1001, 1008):
        path = f"X:/asset/texMaster_1k/body.{tile}.png"
        records[str(tile)] = {"color": {"type":"texture", "path":path, "tile_number":tile},
                              "faces_by_mesh":{"body":[tile-1001]}}
    groups = api["_viewport_materials"](records)
    assert len(groups) == 2
    for key, record in groups.items():
        path = records[key]["color"]["path"]
        assert record["color"]["path"] == path
        cmds.shadingNode.side_effect = ["test_file","test_p2d"]
        api["_create_file_texture"]("test","",path)
        cmds.setAttr.assert_any_call("test_file.uvTilingMode", 0)
        cmds.setAttr.assert_any_call("test_file.fileTextureName", path, type="string")
