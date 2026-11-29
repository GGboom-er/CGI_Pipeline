# ── Blender 材质信息采集（独立API）──
#
# 从 Blender 场景 cache 组采集 per-face Color/Alpha 分配。只有 UDIM 输入按
# 象限拆分；普通贴图直接复用现有文件，不烘焙或创建任何资产贴图。

import os
import json
import time
import hashlib
import re
import sys

from cgi_pipeline.core.material_semantics import MISSING_TILE_COLOR, missing_texture_channel
from cgi_pipeline.core.receipt import make_item, make_receipt
from cgi_pipeline.core.path_guard import is_protected_path
from cgi_pipeline.core.run_archive import create_run_dir


_SKIP_INPUT_NAMES = {'Factor', 'Fac'}
_COLOR_INPUT_NAMES = ['Base Color', 'Color', 'Emission Color', 'Emission', 'Base']

# mesh 完全没有材质 slot 时的降级色。中性灰，与缺贴图的红色区分：
# 无材质件多为 hiddenMesh 一类不参与渲染的附件，不需要醒目告警。
NO_MATERIAL_COLOR = (0.5, 0.5, 0.5)


def _build_dag_path(obj):
    """构建从 cache 开始的 DAG 路径（含 cache）。"""
    path = []
    current = obj
    while current:
        path.append(current.name)
        current = current.parent
    path.reverse()
    try:
        ci = path.index("cache")
        return "|".join(path[ci:])
    except ValueError:
        return "|".join(path)


def _resolve_output_path(payload, params):
    """推导 `_materials.json` 输出路径，优先使用沙盒 `.info`。"""
    output_path = (params.get('output_path') or '').strip()
    if output_path:
        return output_path

    source_path = payload.get('source_path', '') or ''
    source_stem = os.path.splitext(os.path.basename(source_path or 'asset'))[0] or 'asset'

    info_dir = (
        params.get('info_dir')
        or payload.get('info_dir')
        or (payload.get('extra_params') or {}).get('info_dir')
    )
    if not info_dir:
        run_dir = payload.get('run_dir') or (payload.get('extra_params') or {}).get('run_dir')
        if not run_dir and payload.get('task_id'):
            run_dir = create_run_dir(
                payload.get('task_id'),
                payload.get('project', 'default'),
                payload.get('asset_name', 'untitled'),
                payload.get('submitted_at'),
            )
        if run_dir:
            info_dir = os.path.join(str(run_dir), '.info')

    if not info_dir:
        return ''

    return os.path.join(str(info_dir), f'{source_stem}_materials.json')


def _socket_list(sockets):
    if hasattr(sockets, "values"):
        return list(sockets.values())
    return list(sockets or [])


def _socket_index(sockets, target):
    for index, socket in enumerate(_socket_list(sockets)):
        if socket is target or socket == target:
            return index
    return -1


def _group_link(node, output, stack):
    if node.type == 'GROUP' and node.node_tree:
        end = next((n for n in node.node_tree.nodes if n.type == 'GROUP_OUTPUT'
                    and getattr(n, 'is_active_output', True)), None)
        if end:
            index = _socket_index(node.outputs, output)
            if 0 <= index < len(end.inputs):
                return end.inputs[index], (*stack, node)
    if node.type == 'GROUP_INPUT' and stack:
        index = _socket_index(node.outputs, output)
        if 0 <= index < len(stack[-1].inputs):
            return stack[-1].inputs[index], stack[:-1]
    return None, stack


def _active_input(node, *names):
    return next((s for s in _socket_list(node.inputs) if s.name in names
                 and getattr(s, 'enabled', True)), None)


def _trace_image_sources(socket, depth=0, group_stack=(), follow_factors=False):
    """Return existing images influencing a socket, preserving graph priority.

    GROUP_INPUT needs the outer group instance to map an inner interface socket
    back to the actual linked input. This is what makes SP(main) discoverable
    without baking or inventing a texture.
    """
    if not socket or not getattr(socket, "links", None) or depth > 16:
        return []
    link = socket.links[0]
    linked_node = link.from_node
    from_socket = link.from_socket

    if linked_node.type == 'TEX_IMAGE' and linked_node.image:
        channel = "alpha" if from_socket.name.casefold() == "alpha" else "color"
        return [(linked_node.image, channel)]

    if linked_node.type in ('GROUP', 'GROUP_INPUT'):
        inner, stack = _group_link(linked_node, from_socket, group_stack)
        return _trace_image_sources(inner, depth + 1, stack, follow_factors)
    if linked_node.type == 'REROUTE':
        return _trace_image_sources(linked_node.inputs[0], depth + 1, group_stack, follow_factors)
    if linked_node.type in ('MIX', 'MIX_RGB') and getattr(linked_node, 'blend_type', 'MIX') == 'MIX':
        fac = _active_input(linked_node, 'Factor', 'Fac')
        if fac and not fac.links and fac.default_value in (0, 1):
            names = ('A', 'Color1') if fac.default_value == 0 else ('B', 'Color2')
            return _trace_image_sources(_active_input(linked_node, *names), depth + 1, group_stack, follow_factors)

    sources = []
    for node_input in _socket_list(getattr(linked_node, "inputs", [])):
        if not getattr(node_input, 'enabled', True):
            continue
        is_factor = getattr(node_input, "name", "") in _SKIP_INPUT_NAMES
        if getattr(node_input, "links", None) and (follow_factors or not is_factor):
            sources.extend(
                _trace_image_sources(
                    node_input, depth + 1, group_stack, follow_factors
                )
            )
    return sources


def _rgba(value):
    if value is None:
        return None
    if isinstance(value, (float, int)):
        return [float(value)] * 3 + [1.0]
    values = list(value)
    return values if len(values) == 4 else values + [1.0] if len(values) == 3 else None


def _eval_color_from_input(socket, depth=0, stack=()):
    """Evaluate uniform color nodes. Spatially varying values have no single RGBA."""
    if socket is None or depth > 24:
        return None
    if not socket.links:
        return _rgba(getattr(socket, 'default_value', None))
    link = socket.links[0]
    node, out = link.from_node, link.from_socket

    def evaluate(s):
        return _eval_color_from_input(s, depth + 1, stack)

    def scalar(s):
        value = evaluate(s)
        return value[0] if value and value[0] == value[1] == value[2] else None

    if node.type in ('RGB', 'VALUE'):
        return _rgba(out.default_value)
    if node.type == 'REROUTE':
        return evaluate(node.inputs[0])
    if node.type in ('GROUP', 'GROUP_INPUT'):
        inner, outer = _group_link(node, out, stack)
        return _eval_color_from_input(inner, depth + 1, outer)
    if node.type == 'VALTORGB':
        factor = scalar(node.inputs.get('Fac'))
        if factor is not None:
            color = list(node.color_ramp.evaluate(factor))
            return _rgba(color[3]) if out.name == 'Alpha' else color
    if node.type == 'INVERT':
        color = evaluate(node.inputs.get('Color'))
        factor = scalar(_active_input(node, 'Factor', 'Fac'))
        if color and factor is not None:
            return [rgb + factor * (1.0 - 2.0 * rgb) for rgb in color[:3]] + [color[3]]
    if node.type == 'HUE_SAT':
        import colorsys
        base = evaluate(node.inputs.get('Color'))
        fac = scalar(node.inputs.get('Fac'))
        if base and fac == 0:
            return base
        hue, saturation, value = (scalar(node.inputs.get(k)) for k in ('Hue', 'Saturation', 'Value'))
        if base and None not in (fac, hue, saturation, value):
            h, s, v = colorsys.rgb_to_hsv(*base[:3])
            rgb = colorsys.hsv_to_rgb((h + hue - 0.5) % 1, min(1, max(0, s * saturation)), v * value)
            return [base[i] + fac * (rgb[i] - base[i]) for i in range(3)] + [base[3]]
    if node.type in ('MIX', 'MIX_RGB'):
        factor = scalar(_active_input(node, 'Factor', 'Fac'))
        if factor is None:
            return None
        if getattr(node, 'clamp_factor', True):
            factor = min(1, max(0, factor))
        mode = getattr(node, 'blend_type', 'MIX')
        a = evaluate(_active_input(node, 'A', 'Color1'))
        if factor == 0:
            return a
        b = evaluate(_active_input(node, 'B', 'Color2'))
        if factor == 1 and mode == 'MIX':
            return b
        if a and b and mode in ('MIX', 'MULTIPLY', 'ADD', 'SUBTRACT', 'SCREEN'):
            def blend(x, y):
                if mode == 'MULTIPLY':
                    return x * y
                if mode == 'ADD':
                    return x + y
                if mode == 'SUBTRACT':
                    return x - y
                return 1 - (1 - x) * (1 - y) if mode == 'SCREEN' else y
            rgb = [x + factor * (blend(x, y) - x) for x, y in zip(a[:3], b[:3])]
            if getattr(node, 'clamp_result', False) or getattr(node, 'use_clamp', False):
                rgb = [min(1, max(0, c)) for c in rgb]
            return rgb + [a[3]]
    return None


def _find_origin_dir():
    import bpy
    blend_path = bpy.data.filepath
    if not blend_path:
        return None
    blend_dir = os.path.dirname(blend_path)
    blend_name = os.path.basename(blend_path)

    # 1. 优先从 .info/staged_origins.json
    origins_path = os.path.join(blend_dir, ".info", "staged_origins.json")
    if os.path.isfile(origins_path):
        try:
            with open(origins_path, "r", encoding="utf-8") as f:
                origins = json.load(f)
            if origins.get(blend_name):
                return origins[blend_name]
        except Exception:
            pass

    # 2. 从 .info/run_state.json -> audit/{wf_id}.json 读取 FILE_STAGED
    state_path = os.path.join(blend_dir, ".info", "run_state.json")
    if os.path.isfile(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                wf_id = json.load(f).get("wf_id")
            if wf_id:
                from cgi_pipeline.core.bootstrap import cfg as _pipeline_cfg
                audit_path = os.path.join(str(_pipeline_cfg.PROJECT_ROOT), "audit", f"{wf_id}.json")
                if os.path.isfile(audit_path):
                    with open(audit_path, "r", encoding="utf-8") as f:
                        for line in f:
                            try:
                                entry = json.loads(line)
                                if entry.get("status") == "FILE_STAGED":
                                    det = json.loads(entry.get("detail", "{}"))
                                    origin = det.get("origin", "")
                                    if origin and os.path.basename(origin) == blend_name:
                                        return os.path.dirname(origin).replace("\\", "/")
                            except Exception:
                                pass
        except Exception:
            pass

    return None


def _x_path_for_s_texture(path, details=None):
    """S textures use only their exact X counterpart, never another search root."""
    path = _normalize_color_path(path)
    if path[:3].casefold() != 's:/':
        return None
    candidate = 'X:' + path[2:]
    if details is not None:
        details.update(path_policy='s_to_x', remapped_from=path)
    return candidate


def _get_image_path(image, details=None):
    """从 Blender Image 对象获取绝对路径，支持沙盒隔离下穿透回原始工程贴图路径。"""
    import bpy
    fp = image.filepath_from_user()
    if not fp:
        return ""
    path = os.path.normpath(os.path.abspath(bpy.path.abspath(fp))).replace("\\", "/")
    x_path = _x_path_for_s_texture(path, details)
    if x_path is not None:
        return x_path
    if os.path.isfile(path):
        return path

    origin_dir = _find_origin_dir()
    if origin_dir:
        raw_fp = image.filepath.replace("\\", "/")
        if raw_fp.startswith("//"):
            raw_fp = raw_fp[2:]
        candidate = os.path.normpath(os.path.join(origin_dir, raw_fp)).replace("\\", "/")
        x_path = _x_path_for_s_texture(candidate, details)
        if x_path is not None:
            return x_path
        if os.path.isfile(candidate):
            return candidate
        tex_sub = os.path.normpath(os.path.join(origin_dir, "output", "textures", os.path.basename(raw_fp))).replace("\\", "/")
        if os.path.isfile(tex_sub):
            return tex_sub

    return path


def _is_1k_image(path):
    """Read only the image header. A 1K texture has a longest side of 1024 pixels."""
    try:
        import OpenImageIO as oiio
    except ImportError:
        from PIL import Image
        try:
            with Image.open(path) as image:
                return max(image.size) == 1024
        except (OSError, ValueError):
            return False
    image = oiio.ImageInput.open(path)
    if not image:
        return False
    try:
        spec = image.spec()
        return max(spec.width, spec.height) == 1024
    finally:
        image.close()


def _preview_image_path(path):
    """Prefer the matching 1K texture, then its Master or the referenced original."""
    parts = path.replace(chr(92), '/').split('/')
    for index in range(len(parts) - 2, -1, -1):
        if parts[index].casefold() not in (
            'texmaster', 'texmaster_1k', 'texmaster_2k', 'texmaster_4k', 'texmaster_8k',
        ):
            continue
        parts[index] = 'texMaster_1k'
        candidate = '/'.join(parts)
        if os.path.isfile(candidate) and _is_1k_image(candidate):
            return candidate
        parts[index] = 'texMaster'
        master = '/'.join(parts)
        if os.path.isfile(master):
            return master
        break
    return path if os.path.isfile(path) else None


def _derive_tile_tex_path(template_path, tile, real_tiles=None, *, allow_origin_fallback=True):
    """把 UDIM 模板路径解析成目标 tile 的准确文件路径。"""
    template_path = _normalize_color_path(template_path)
    directory = os.path.dirname(template_path)
    filename = os.path.basename(template_path)
    tile_str = str(tile)

    if real_tiles is not None and tile not in real_tiles:
        raise ValueError(f"图像 {template_path} 未声明 UDIM {tile}")

    origin_dir = _find_origin_dir() if allow_origin_fallback else None

    def _pick_existing(candidate):
        preview = _preview_image_path(candidate)
        if preview:
            return preview
        if origin_dir:
            cand_name = os.path.basename(candidate)
            fallback = os.path.normpath(os.path.join(origin_dir, "output", "textures", cand_name)).replace("\\", "/")
            return _preview_image_path(fallback)
        return None

    if '<UDIM>' in filename:
        candidate = _normalize_color_path(
            os.path.join(directory, filename.replace('<UDIM>', tile_str))
        )
        existing = _pick_existing(candidate)
        if existing:
            return existing
        raise ValueError(f"UDIM {tile} 没有对应的 1K 或 Master 贴图: {candidate}")

    anchors = [str(t) for t in (real_tiles or [])]
    for anchor in anchors:
        pattern = rf'(?<!\d){re.escape(anchor)}(?!\d)'
        if re.search(pattern, filename):
            candidate = _normalize_color_path(
                os.path.join(directory, re.sub(pattern, tile_str, filename, count=1))
            )
            existing = _pick_existing(candidate)
            if existing:
                return existing
            raise ValueError(f"UDIM {tile} 没有对应的 1K 或 Master 贴图: {candidate}")
    raise ValueError(
        f"无法从 Color 路径定位 UDIM {tile}: {template_path}；"
        f"Blender 声明 tiles={sorted(int(t) for t in (real_tiles or []))}"
    )


def _group_indices(values, faces=None):
    """Partition face indices by slot or tile; retain polygon order within each group."""
    import numpy as np
    if np.min(values) == np.max(values):
        yield int(values[0]), faces if faces is not None else np.arange(len(values), dtype=np.int32)
        return
    order = np.argsort(values, kind='stable')
    sorted_values = values[order]
    boundaries = np.flatnonzero(sorted_values[1:] != sorted_values[:-1]) + 1
    for group in np.split(order, boundaries):
        yield int(values[group[0]]), group if faces is None else faces[group]


def _mesh_udim_tiles(mesh):
    """Bulk read one active UV array. Map each polygon by its loop UV centroid."""
    import numpy as np
    layer = next((layer for layer in mesh.uv_layers if layer.active_render), mesh.uv_layers.active)
    if not layer:
        raise ValueError("UDIM 材质所在 mesh 没有活动 UV set")
    starts = np.empty(len(mesh.polygons), dtype=np.int32)
    mesh.polygons.foreach_get('loop_start', starts)
    coords = np.empty((len(mesh.loops), 2), dtype=np.float32)
    layer.uv.foreach_get('vector', coords.ravel())
    counts = np.diff(starts, append=len(mesh.loops))
    cells = np.floor(np.add.reduceat(coords, starts, axis=0, dtype=np.float64) / counts[:, None])
    u, v = cells.T
    valid = np.isfinite(u) & np.isfinite(v) & (u >= 0) & (u <= 9) & (v >= 0)
    tiles = np.zeros(len(starts), dtype=np.int64)
    tiles[valid] = 1001 + u[valid] + 10 * v[valid]
    return tiles


def _shader_nodes(socket, stack=(), depth=0):
    if not socket or not socket.links or depth > 24:
        return []
    link = socket.links[0]
    node = link.from_node
    if node.type in ('GROUP', 'GROUP_INPUT'):
        inner, outer = _group_link(node, link.from_socket, stack)
        return _shader_nodes(inner, outer, depth + 1)
    if node.type == 'REROUTE':
        return _shader_nodes(node.inputs[0], stack, depth + 1)
    if node.type in ('ADD_SHADER', 'MIX_SHADER'):
        branches = [s for s in node.inputs if s.name != 'Fac']
        if node.type == 'MIX_SHADER':
            fac = _eval_color_from_input(node.inputs.get('Fac'), stack=stack)
            if fac and fac[0] in (0, 1):
                branches = [branches[int(fac[0])]]
        return [item for branch in branches for item in _shader_nodes(branch, stack, depth + 1)]
    return [(node, stack)]


def _preview_base_socket(socket, stack):
    """Follow the color carrier. Scalar grading controls and overlays are separate inputs."""
    original = socket, stack
    for _ in range(32):
        if not socket or not socket.links:
            return socket, stack
        link = socket.links[0]
        node = link.from_node
        if node.type in ('GROUP', 'GROUP_INPUT'):
            socket, stack = _group_link(node, link.from_socket, stack)
        elif node.type == 'REROUTE':
            socket = node.inputs[0]
        elif node.type in ('MIX', 'MIX_RGB'):
            fac = _active_input(node, 'Factor', 'Fac')
            use_b = (getattr(node, 'blend_type', 'MIX') == 'MIX' and fac
                     and not fac.links and fac.default_value == 1)
            socket = _active_input(node, *(('B', 'Color2') if use_b else ('A', 'Color1')))
        elif node.type in ('HUE_SAT', 'CURVE_RGB', 'GAMMA', 'BRIGHTCONTRAST', 'INVERT'):
            socket = node.inputs.get('Color')
        else:
            return socket, stack
    return original


def _texture_info_from_input(socket, for_color, stack=()):
    sources = []
    seen = set()
    for image, channel in _trace_image_sources(socket, group_stack=stack, follow_factors=not for_color):
        path_details = {}
        path = _get_image_path(image, path_details)
        identity = path.casefold()
        if identity in seen:
            continue
        seen.add(identity)
        sources.append((image, path, channel, path_details))
    if not sources:
        return None

    image, path, channel, path_details = sources[0]
    is_udim = getattr(image, 'source', '') == 'TILED'
    info = {
        "type": "texture",
        "path": path,
        "is_udim": is_udim,
        "udim_tiles": [tile.number for tile in image.tiles] if is_udim else [],
        "approximation": "direct" if len(sources) == 1 else "primary_image",
        **path_details,
    }
    if len(sources) == 1 and socket.links[0].from_node.type not in ('TEX_IMAGE', 'REROUTE'):
        info["approximation"] = "primary_image"
    if len(sources) > 1:
        info["source_image_count"] = len(sources)
    if not for_color:
        info["channel"] = "alpha" if channel == "alpha" else "luminance"
    return info


def _shader_inputs(mat):
    tree = mat.node_tree
    if hasattr(tree, 'get_output_node'):
        import bpy
        engine = bpy.context.scene.render.engine
        target = 'CYCLES' if engine == 'CYCLES' else 'EEVEE' if 'EEVEE' in engine else 'ALL'
        output = tree.get_output_node(target)
    else:
        output = next((n for n in tree.nodes if n.type == 'OUTPUT_MATERIAL'
                       and getattr(n, 'is_active_output', True)), None)
    surface = output.inputs.get('Surface') if output else None
    if surface and surface.links:
        yield surface, _shader_nodes(surface)


def _solid_color(socket):
    value = getattr(socket, "default_value", [0.8, 0.8, 0.8, 1.0])
    values = list(value) if hasattr(value, '__iter__') else [float(value)] * 3
    if len(values) == 3:
        values.append(1.0)
    return {
        "type": "solid",
        "value": [round(float(component), 4) for component in values[:4]],
    }


def _linked_preview_color(socket, stack=()):
    base, groups = _preview_base_socket(socket, stack)
    if base is None:
        return None
    texture = _texture_info_from_input(base, for_color=True, stack=groups)
    if texture:
        return texture
    value = _eval_color_from_input(socket, stack=stack)
    if value is None and base != socket:
        value = _eval_color_from_input(base, stack=groups)
    if value is not None:
        return {'type': 'solid', 'value': value, 'approximation': 'node_value'}
    return None


def _extract_material_color(mat):
    """Extract the best existing Color representation without baking."""
    if not mat.use_nodes or not mat.node_tree:
        values = list(getattr(mat, "diffuse_color", [0.8, 0.8, 0.8, 1.0]))
        return {
            "type": "solid",
            "value": [round(float(value), 4) for value in values[:4]],
        }

    for surface_input, bsdf_nodes in _shader_inputs(mat):
        # A connected Emission Color is more informative than an unconnected
        # Base Color default. Check every linked candidate before any default.
        for shader_node, stack in bsdf_nodes:
            for input_name in _COLOR_INPUT_NAMES:
                color_input = shader_node.inputs.get(input_name)
                if not color_input or not color_input.links:
                    continue
                color = _linked_preview_color(color_input, stack)
                if color:
                    return color

        for shader_node, stack in bsdf_nodes:
            for input_name in _COLOR_INPUT_NAMES:
                color_input = shader_node.inputs.get(input_name)
                if color_input:
                    result = _solid_color(color_input)
                    if color_input.links:
                        result["approximation"] = "socket_default"
                    return result

        surface_color = _eval_color_from_input(surface_input)
        if surface_color:
            return {"type": "solid", "value": surface_color, "approximation": "node_value"}

    return {"type": "solid", "value": [round(float(v), 4) for v in mat.diffuse_color],
            "approximation": "material_display_color"}


def _extract_material_alpha(mat):
    """Extract final shader Alpha only; Transmission is intentionally ignored."""
    if not mat:
        return {"type": "value", "value": 1.0}
    if not mat.use_nodes or not mat.node_tree:
        values = list(getattr(mat, "diffuse_color", [0.8, 0.8, 0.8, 1.0]))
        return {
            "type": "value",
            "value": round(float(values[3] if len(values) > 3 else 1.0), 4),
        }

    for _surface_input, bsdf_nodes in _shader_inputs(mat):
        for shader_node, stack in bsdf_nodes:
            alpha_input = shader_node.inputs.get('Alpha')
            if not alpha_input:
                continue
            if alpha_input.links:
                texture = _texture_info_from_input(alpha_input, for_color=False, stack=stack)
                if texture:
                    return texture
                value = getattr(alpha_input, "default_value", 1.0)
                if hasattr(value, '__iter__'):
                    value = list(value)[0]
                return {
                    "type": "value",
                    "value": round(float(value), 4),
                    "approximation": "socket_default",
                }
            value = getattr(alpha_input, "default_value", 1.0)
            if hasattr(value, '__iter__'):
                value = list(value)[0]
            return {"type": "value", "value": round(float(value), 4)}
    return {"type": "value", "value": 1.0}


def _normalize_color_path(path):
    return os.path.normpath(str(path or "")).replace("\\", "/")

def _material_requires_tiles(color_info, alpha_info, emission_info=None):
    return any(
        (info.get('type') == 'texture' and info.get('is_udim'))
        or (info.get('type') == 'graph' and any(node.get('texture', {}).get('is_udim')
                                               for node in info['nodes'].values()))
        for info in (color_info, alpha_info, emission_info or {})
    )


def _output_texture(info, tile, label, missing=None):
    """解析该 tile 的贴图路径；UDIM 缺图时返回 None 交调用方降级。

    UDIM 象限有 UV 但没有对应贴图文件（未声明该 tile，或声明了但文件不在磁盘）
    不再中止整链：登记到 missing 后返回 None，由 _output_color / _output_alpha
    降级成 solid / 不透明，让链跑完并在 receipt 里列出降级项。
    普通图缺失也记录源路径并在当前通道降级。
    """
    path = _normalize_color_path(info.get("path", ""))
    if info.get("is_udim"):
        try:
            path = _derive_tile_tex_path(
                path, tile, info.get("udim_tiles"),
                allow_origin_fallback=info.get('path_policy') != 's_to_x',
            )
        except ValueError as exc:
            if missing is not None:
                missing.append({
                    "label": label,
                    "tile": tile,
                    "declared_tiles": sorted(
                        int(t) for t in (info.get("udim_tiles") or [])
                    ),
                    "template_path": path,
                    "reason": str(exc),
                })
            return None
    else:
        preview = _preview_image_path(path)
        if not preview:
            if missing is not None:
                missing.append({'label': label, 'tile': None, 'declared_tiles': [],
                                'template_path': path, 'source_path': info.get('remapped_from', path),
                                'reason': f'{label} 未找到对应的 1K 或 Master 贴图: {path}'})
            return None
        path = preview
    output = {"type": "texture", "path": _normalize_color_path(path)}
    if info.get('is_udim'):
        output['tile_number'] = tile
    for key in ("channel", "approximation", "source_image_count"):
        if key in info:
            output[key] = info[key]
    return output


def _missing_mode(info):
    if info.get('path_policy') == 's_to_x':
        return 'missing_x_texture'
    return 'missing_udim_tile' if info.get('is_udim') else 'missing_texture'


def _output_graph(info, tile, missing, channel):
    nodes = {}
    for key, source in info['nodes'].items():
        node = dict(source)
        if 'texture' in node:
            node['texture'] = _output_texture(node['texture'], tile, channel, missing)
            if node['texture'] is None:
                node['texture'] = dict(missing_texture_channel('color'),
                                       approximation=_missing_mode(source['texture']))
        nodes[key] = node
    return dict(info, nodes=nodes)


def _output_color(color_info, tile=None, missing=None):
    if color_info.get('type') == 'graph':
        return _output_graph(color_info, tile, missing, 'Color')
    if color_info.get("type") == "texture":
        output = _output_texture(color_info, tile, "Color", missing)
        if output is not None:
            return output
        # UDIM 缺图降级：醒目报错色，便于在视口里定位缺贴图的面
        return {
            "type": "solid",
            "value": list(MISSING_TILE_COLOR),
            "approximation": _missing_mode(color_info),
        }
    values = list(color_info.get("value", [0.8, 0.8, 0.8, 1.0]))
    output = {
        "type": "solid",
        "value": [round(float(value), 4) for value in values[:3]],
    }
    if color_info.get("approximation"):
        output["approximation"] = color_info["approximation"]
    if color_info.get("color_space"):
        output["color_space"] = color_info["color_space"]
    return output


def _output_alpha(alpha_info, tile=None, missing=None):
    if alpha_info.get('type') == 'graph':
        return _output_graph(alpha_info, tile, missing, 'Alpha')
    if alpha_info.get("type") == "texture":
        output = _output_texture(alpha_info, tile, "Alpha", missing)
        if output is not None:
            return output
        # UDIM 缺图降级：不透明，不猜测遮挡关系
        return {
            "type": "value",
            "value": 1.0,
            "approximation": _missing_mode(alpha_info),
        }
    output = {
        "type": "value",
        "value": round(float(alpha_info.get("value", 1.0)), 4),
    }
    if alpha_info.get("approximation"):
        output["approximation"] = alpha_info["approximation"]
    return output


def _entry_identity(color, alpha, emission=None):
    channels = (color, alpha) if emission is None else (color, alpha, emission)
    return tuple(json.dumps(channel, sort_keys=True, ensure_ascii=True) for channel in channels)


def _material_base_name(color_info, alpha_info, tile=None, degraded=False):
    if color_info.get('type')=='graph':
        return color_info['name'] + (f'_{tile}' if tile is not None else '')
    if degraded:
        # 降级条目单独命名，便于在 Maya outliner / hypershade 里一眼认出缺图象限
        return "missingTexture_RED"

    texture_info = color_info if color_info.get("type") == "texture" else alpha_info
    if texture_info.get("type") == "texture":
        stem = os.path.splitext(os.path.basename(texture_info.get("path", "")))[0] or "texture"
        stem = stem.replace("<UDIM>", "UDIM")
        for declared_tile in texture_info.get("udim_tiles") or []:
            stem = re.sub(
                rf'(?<!\d){int(declared_tile)}(?!\d)', 'UDIM', stem, count=1
            )
        return f"{stem}_{tile}" if tile is not None else stem

    rgb = list(color_info.get("value", [0.8, 0.8, 0.8]))[:3]
    encoded = "_".join(
        f"{max(0, min(255, round(float(value) * 255))):02x}" for value in rgb
    )
    return f"solid_{encoded}"


def _no_material_reason_text(item):
    """把无材质成因写成人读的一句话，供 receipt items 与 warnings 共用。"""
    slot_count = item.get("slot_count", 0)
    if item.get("reason") == "empty_slot" or slot_count:
        return f"材质 slot 为空（slot 数={slot_count}，槽内无材质）"
    return "无材质 slot（slot 数=0）"


def _unique_entry_name(base_name, identity, entries):
    if base_name not in entries:
        return base_name
    suffix = hashlib.sha1(repr(identity).encode("utf-8")).hexdigest()[:8]
    return f"{base_name}_{suffix}"


def _preview_appearance(material):
    """Collect a base-color preview and retain image-driven visibility and glow."""
    from .color_graph import capture

    if not material.use_nodes:
        return _extract_material_color(material), _extract_material_alpha(material), None

    surface = next(_shader_inputs(material), (None, None))[0]
    shader = surface.links[0].from_node if surface else None
    if shader is None or shader.type != 'BSDF_PRINCIPLED':
        return _extract_material_color(material), _extract_material_alpha(material), None

    base = shader.inputs['Base Color']
    opacity = shader.inputs['Alpha']
    glow = shader.inputs['Emission Color']
    strength = shader.inputs['Emission Strength']
    color = _linked_preview_color(base) if base.is_linked else None
    if color is None:
        color = _solid_color(base)
        if base.is_linked:
            color['approximation'] = 'socket_default'
    if color['type'] == 'solid':
        color['color_space'] = 'linear_srgb'
    alpha = {'type': 'value', 'value': float(opacity.default_value)}
    emission = None
    def graph(socket, channel):
        try:
            result = capture(socket, (), sys.modules[__name__])
        except ValueError as exc:
            raise ValueError(f'{material.name} / {channel}：{exc}') from exc
        return dict(result, name=material.name)

    if opacity.is_linked:
        if _trace_image_sources(opacity, follow_factors=True):
            alpha = graph(opacity, 'Alpha')
        else:
            value = _eval_color_from_input(opacity)
            if value is None:
                alpha['approximation'] = 'socket_default'
            else:
                alpha['value'] = sum(component * weight for component, weight in zip(value, (0.2126, 0.7152, 0.0722)))

    glow_color = _eval_color_from_input(glow)
    image_glow = glow.is_linked and bool(_trace_image_sources(glow, follow_factors=True))
    if image_glow or (glow_color and any(glow_color[:3])):
        gain = _eval_color_from_input(strength)
        if gain is None:
            if image_glow:
                raise ValueError(f'{material.name} / Emission：当前不支持随位置变化的发光强度')
        elif gain[0] > 0:
            if image_glow:
                emission = dict(graph(glow, 'Emission'), gain=gain[0])
            else:
                emission = {'type': 'solid', 'value': [v * gain[0] for v in glow_color[:3]],
                            'color_space': 'linear_srgb'}
    return color, alpha, emission


def extract_materials(export_objects, *, preserve_preview_appearance=False, generated_materials=None):
    """Collect final Color/Alpha entries and per-face ownership as schema v3.

    读取原始 mesh 的面、UV 和对象材质槽，与关闭修改器的 ABC 导出保持一致。
    """
    import numpy as np

    materials = {}
    ids_by_identity = {}
    material_cache = {}
    missing_tile_items = []
    no_material_items = []
    empty_mesh_items = []
    path_remaps = {}
    mesh_count = 0
    generated_items = []
    generated_colors = {}

    for obj in export_objects:
        if obj.type != 'MESH':
            continue
        mesh_count += 1

        mesh = obj.data
        if not mesh:
            raise ValueError(f"{_build_dag_path(obj)} 无法取得基础 mesh")

        dag_path = _build_dag_path(obj)
        if not mesh.polygons:
            # 无面 mesh（空壳/定位件）没有逐面材质可采，跳过而非中止整链；
            # 几何本身仍由 blender_export_abc 照常导出。
            empty_mesh_items.append(dag_path)
            continue
        slot_ids = np.empty(len(mesh.polygons), dtype=np.int32)
        mesh.polygons.foreach_get("material_index", slot_ids)
        generated = generated_materials.get(obj) if generated_materials else None
        generated_color = None
        if generated:
            material, producers = generated
            if material not in generated_colors:
                color = _extract_material_color(material)
                if color.get('type') != 'solid' or color.get('approximation') in {
                    'socket_default', 'material_display_color',
                }:
                    raise ValueError(f'{dag_path} / {material.name}：发束底色无法确认可用于原发片的纯色')
                generated_colors[material] = dict(color, color_space='linear_srgb')
            generated_color = generated_colors[material]
            generated_items.append({'mesh': dag_path, 'material': material.name, 'producers': producers,
                                    'color': generated_color['value'][:3], 'face_count': len(mesh.polygons)})
        slots = obj.material_slots
        slot_groups = []
        unassigned_faces = []
        for slot, faces in _group_indices(slot_ids):
            material = slots[slot].material if 0 <= slot < len(slots) else None
            if material is None and generated_color is None:
                unassigned_faces.extend(faces.tolist())
            else:
                slot_groups.append((material, faces))
        face_tiles = None
        if unassigned_faces:
            color = {
                "type": "solid",
                "value": list(NO_MATERIAL_COLOR),
                "approximation": "no_material_slot",
            }
            alpha = {"type": "value", "value": 1.0}
            identity = _entry_identity(color, alpha)
            entry_id = ids_by_identity.get(identity)
            if entry_id is None:
                entry_id = _unique_entry_name("noMaterial", identity, materials)
                ids_by_identity[identity] = entry_id
                materials[entry_id] = {
                    "color": color,
                    "alpha": alpha,
                    "faces_by_mesh": {},
                    "source": {
                        "mode": "no_material",
                        "tile": None,
                        "materials": [],
                    },
                }
            materials[entry_id]["faces_by_mesh"].setdefault(dag_path, []).extend(
                unassigned_faces
            )
            slot_count = len(slots)
            no_material_items.append({
                "mesh": dag_path,
                "face_count": len(unassigned_faces),
                "slot_count": slot_count,
                # 两种成因分开记：完全没有 slot，或 slot 存在但没装材质。
                # 前者是建模时就没建材质，后者多为材质被删后留下空槽。
                "reason": "no_slot" if slot_count == 0 else "empty_slot",
            })

        for material, faces in slot_groups:
            key = material.as_pointer() if material else None
            if key not in material_cache:
                if material is None:
                    material_cache[key] = (None, {'type': 'value', 'value': 1.0}, None)
                elif not preserve_preview_appearance:
                    material_cache[key] = (_extract_material_color(material), _extract_material_alpha(material), None)
                else:
                    material_cache[key] = _preview_appearance(material)
            color_info, alpha_info, emission = material_cache[key]
            source_material = generated[0] if generated else material
            if generated_color is not None:
                color_info = generated_color
            graph_nodes = [node for info in (color_info, alpha_info, emission or {}) if info.get('type') == 'graph'
                           for node in info['nodes'].values() if 'texture' in node]
            if graph_nodes:
                active_uv = mesh.uv_layers.active
                render_uv = next((uv for uv in mesh.uv_layers if uv.active_render), None)
                named = {name for node in graph_nodes for name in node.get('uv_names', ())}
                if not active_uv or (render_uv and render_uv.name != active_uv.name) or named - {active_uv.name}:
                    raise ValueError(f'{dag_path} / {source_material.name}：材质需要与 ABC 一致的活动 UV')
            if _material_requires_tiles(color_info, alpha_info, emission):
                if face_tiles is None:
                    face_tiles = _mesh_udim_tiles(mesh)
                tile_groups = _group_indices(face_tiles[faces], faces)
            else:
                tile_groups = [(None, faces)]

            for info in (color_info, alpha_info):
                if info.get('path_policy') == 's_to_x':
                    path_remaps[info['remapped_from']] = info['path']

            for tile, entry_faces in tile_groups:
                if tile == 0:
                    raise ValueError(f"{dag_path} / {source_material.name} 的 UDIM 面缺少有效 UV 坐标")
                tile_missing = []
                channels = {'color': _output_color(color_info, tile, tile_missing),
                            'alpha': _output_alpha(alpha_info, tile, tile_missing), 'emission': emission}
                if emission and emission.get('type') == 'graph':
                    channels['emission'] = _output_graph(emission, tile, tile_missing, 'Emission')
                if tile_missing:
                    if preserve_preview_appearance:
                        raise ValueError(f'{dag_path} / {source_material.name}：{tile_missing[0]["reason"]}')
                    channels['color'] = missing_texture_channel('color')
                    channels['alpha'] = {'type': 'value', 'value': 1.0}
                for record in tile_missing:
                    missing_tile_items.append({
                        "mesh": dag_path,
                        "material": source_material.name,
                        "face_count": len(entry_faces),
                        **record,
                    })
                identity = _entry_identity(channels['color'], channels['alpha'], channels['emission'])
                entry_id = ids_by_identity.get(identity)
                if entry_id is None:
                    entry_id = _unique_entry_name(
                        _material_base_name(
                            color_info, alpha_info, tile, bool(tile_missing)
                        ),
                        identity,
                        materials,
                    )
                    ids_by_identity[identity] = entry_id
                    materials[entry_id] = {
                        "color": channels['color'],
                        "alpha": channels['alpha'],
                        "faces_by_mesh": {},
                        "source": {
                            "mode": "udim" if tile is not None else "direct",
                            "tile": tile,
                            "materials": [source_material.name],
                        },
                    }
                    if channels['emission'] is not None:
                        materials[entry_id]['emission'] = channels['emission']
                elif source_material.name not in materials[entry_id]["source"]["materials"]:
                    materials[entry_id]["source"]["materials"].append(source_material.name)
                materials[entry_id]["faces_by_mesh"].setdefault(
                    dag_path, []
                ).extend(entry_faces.tolist())

    if mesh_count == 0:
        raise ValueError("cache 组下没有可采集的 mesh")

    return {
        "schema_version": 3,
        "materials": materials,
        "missing_tiles": missing_tile_items,
        "no_material_meshes": no_material_items,
        "empty_meshes": empty_mesh_items,
        "texture_path_remaps": path_remaps,
        "generated_preview_materials": generated_items,
    }


def execute(payload: dict) -> dict:
    t0 = time.time()
    import bpy

    params = payload.get('parameters', {})
    output_path = _resolve_output_path(payload, params)
    cache_group_name = (params.get('cache_group') or '').strip()

    if not output_path:
        return make_receipt('blender_extract_materials', 'ERROR', t0,
                           error='无法确定输出路径: output_path 为空，且无法从任务沙盒推导 .info 目录')

    if not cache_group_name:
        return make_receipt('blender_extract_materials', 'ERROR', t0,
                           summary_input=os.path.basename(output_path),
                           error='缺少必填参数 cache_group。请由 workflow 从项目配置传入。')

    if is_protected_path(output_path):
        return make_receipt('blender_extract_materials', 'BLOCKED', t0,
                           error=f'输出路径 "{output_path}" 位于只读/受保护区域，禁止写入。')

    blender_obj_name = cache_group_name.split('|')[-1]
    cache_grp = bpy.data.objects.get(blender_obj_name) or bpy.data.objects.get('cache') or bpy.data.objects.get('geo')
    if not cache_grp:
        objs = [o.name for o in bpy.data.objects][:20]
        return make_receipt('blender_extract_materials', 'ERROR', t0,
                           error=f"场景中未找到 '{cache_group_name}' 组。当前对象: {objs}")

    export_objects = []

    def collect_hierarchy(parent):
        export_objects.append(parent)
        for child in parent.children:
            collect_hierarchy(child)

    collect_hierarchy(cache_grp)

    try:
        if params.get('preserve_preview_appearance'):
            from .generated_preview import find_generated_preview_materials

            generated = find_generated_preview_materials(export_objects, bpy.context.view_layer.objects)
            mat_data = extract_materials(export_objects, preserve_preview_appearance=True,
                                         generated_materials=generated)
        else:
            mat_data = extract_materials(export_objects)
    except (OSError, ValueError, RuntimeError) as exc:
        return make_receipt(
            'blender_extract_materials', 'ERROR', t0,
            summary_input=os.path.basename(output_path),
            error=str(exc),
        )

    materials = mat_data.get("materials") or {}
    missing_tiles = mat_data.get("missing_tiles") or []
    no_material_meshes = mat_data.get("no_material_meshes") or []
    empty_meshes = mat_data.get("empty_meshes") or []
    generated_items = mat_data.get("generated_preview_materials") or []
    mat_count = len(materials)
    material_names = sorted(materials)
    mesh_names = set()
    approximation_items = []
    for material_name, material_data in materials.items():
        mesh_names.update((material_data.get("faces_by_mesh") or {}).keys())
        for channel in ("color", "alpha", "emission"):
            info = material_data.get(channel) or {}
            mode = info.get("approximation")
            if mode and mode != "direct":
                approximation_items.append({
                    "material": material_name,
                    "channel": channel,
                    "mode": mode,
                    "source_image_count": info.get("source_image_count", 0),
                })
    mesh_count = len(mesh_names)

    out_dir = os.path.dirname(output_path)
    if out_dir and not os.path.exists(out_dir):
        os.makedirs(out_dir)

    # 落盘只写 schema v3 契约字段；missing_tiles 是诊断信息，只进 receipt
    with open(output_path, 'w', encoding='utf-8') as fp:
        json.dump(
            {
                "schema_version": mat_data.get("schema_version", 3),
                "materials": materials,
            },
            fp, ensure_ascii=False, indent=2,
        )

    missing_items = [
        make_item(
            f"{item['mesh']} / {item['material']}",
            f"WARN: {item.get('label')} 贴图缺失，已降级为纯色 lambert "
            f"({item['face_count']} 面) {item['reason']}",
        )
        for item in missing_tiles
    ]
    missing_items.extend(
        make_item(
            item.get('mesh', '?'),
            f"WARN: {_no_material_reason_text(item)}，"
            f"已降级为中性灰 lambert ({item.get('face_count', 0)} 面)",
        )
        for item in no_material_meshes
    )
    missing_items.extend(
        make_item(path, "WARN: 无 polygon，已跳过材质采集（几何仍照常导出）")
        for path in empty_meshes
    )

    return make_receipt(
        api_id='blender_extract_materials',
        status='SUCCESS',
        start_time=t0,
        summary_input=os.path.basename(output_path),
        summary_action='材质信息采集',
        summary_count=mat_count,
        summary_label='材质条目',
        items=missing_items + [
            make_item(item['mesh'], f"几何节点输出材质 {item['material']}，按原发片面号写入底色")
            for item in generated_items
        ],
        output={
            'output_path': output_path,
            'result': {
                'materials_path': output_path,
                'schema_version': 3,
                'material_count': mat_count,
                'material_names': material_names,
                'mesh_count': mesh_count,
                'cache_group': cache_group_name,
                'udim_material_count': sum(
                    1 for data in materials.values()
                    if (data.get("source") or {}).get("mode") == "udim"
                ),
                'color_texture_count': sum(
                    1 for data in materials.values()
                    if (data.get("color") or {}).get("type") == "texture"
                ),
                'alpha_texture_count': sum(
                    1 for data in materials.values()
                    if (data.get("alpha") or {}).get("type") == "texture"
                ),
                'approximation_count': len(approximation_items),
                'approximation_items': approximation_items,
                'generated_preview_count': len(generated_items),
                'generated_preview_materials': generated_items,
                'missing_tile_count': len(missing_tiles),
                'missing_tiles': missing_tiles[:20],
                'texture_path_remaps': mat_data.get('texture_path_remaps', {}),
                'no_material_mesh_count': len(no_material_meshes),
                'no_material_meshes': no_material_meshes[:20],
                'empty_mesh_count': len(empty_meshes),
                'empty_meshes': empty_meshes[:20],
                'warnings': [
                    f"{item.get('mesh')} / {item.get('material')} 的 "
                    f"{item['label']} 缺贴图，{item['reason']}"
                    for item in missing_tiles[:20]
                ] + [
                    f"{item.get('mesh')} {_no_material_reason_text(item)}，已降级为中性灰"
                    for item in no_material_meshes[:20]
                ] + [
                    f"{path} 无 polygon，已跳过材质采集"
                    for path in empty_meshes[:20]
                ],
            },
        },
    )
