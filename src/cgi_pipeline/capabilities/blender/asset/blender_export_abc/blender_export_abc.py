# ── Blender 导出 ABC（原子API）──

from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

import base64
import json
import zlib
import os
import time

from cgi_pipeline.core.receipt import make_receipt
from cgi_pipeline.core.path_guard import is_protected_path
from cgi_pipeline.core.run_archive import create_run_dir


def _resolve_abc_path(payload, params):
    """推导 ABC 输出路径，优先使用沙盒 `.info`。"""
    abc_path = (params.get('abc_path') or '').strip()
    if abc_path:
        return abc_path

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

    return os.path.join(str(info_dir), f'{source_stem}.abc')


def _restore_selection(layer, selected, active):
    for obj in layer.objects:
        wanted = obj in selected
        if obj.select_get(view_layer=layer) != wanted:
            obj.select_set(wanted, view_layer=layer)
    layer.objects.active = active


def _temporary_attr(stack, obj, key, value):
    previous = getattr(obj, key)
    if previous != value:
        stack.callback(setattr, obj, key, previous)
        setattr(obj, key, value)


def _source_mesh_warnings(objects):
    import numpy as np

    warnings = []
    for obj in objects:
        if obj.type != 'MESH':
            continue
        mesh = obj.data
        if not len(mesh.polygons):
            warnings.append({
                'name': obj.name, 'code': 'NO_POLYGONS',
                'detail': f'无多边形，{len(mesh.vertices)} 个源点、{len(mesh.edges)} 条边',
                'vertices': len(mesh.vertices), 'edges': len(mesh.edges),
            })
            continue
        vectors = np.empty(len(mesh.corner_normals) * 3, dtype=np.float32)
        mesh.corner_normals.foreach_get('vector', vectors)
        corners = np.flatnonzero((vectors.reshape(-1, 3) == 0).all(axis=1))
        if corners.size:
            starts = np.empty(len(mesh.polygons), dtype=np.int32)
            mesh.polygons.foreach_get('loop_start', starts)
            faces = np.unique(np.searchsorted(starts, corners, side='right') - 1)
            warnings.append({
                'name': obj.name,
                'detail': f'源模型有 {corners.size} 个零长度面角法线，涉及 {faces.size} 个面',
                'code': 'ZERO_CORNER_NORMAL',
                'corners': corners.tolist(),
                'faces': faces.tolist(),
            })
    return warnings


def _store_generated_normals(objects, restore):
    """Blender can omit normals from a smooth mesh with no custom normal layer."""
    import numpy as np
    key = 'cgiGeneratedCornerNormalsV1'
    for obj in objects:
        if obj.type != 'MESH' or obj.data.has_custom_normals or not len(obj.data.loops):
            continue
        mesh = obj.data
        values = np.empty(len(mesh.loops) * 3, dtype=np.float32)
        mesh.corner_normals.foreach_get('vector', values)
        # Blender polygon order, Alembic Y-up object space, little-endian floats.
        vectors = values.reshape(-1, 3)[:, [0, 2, 1]].copy()
        vectors[:, 2] *= -1
        encoded = base64.b64encode(zlib.compress(vectors.astype('<f4').tobytes())).decode('ascii')
        if key in obj:
            restore.callback(obj.__setitem__, key, obj[key])
        else:
            restore.callback(obj.__delitem__, key)
        obj[key] = encoded


def _explicit_edge_tables(objects):
    """Alembic PolyMesh has no edge table. Carry connectivity for loose components."""
    import numpy as np
    tables = {}
    for obj in objects:
        if obj.type != 'MESH':
            continue
        mesh = obj.data
        loose = np.empty(len(mesh.edges), dtype=bool)
        mesh.edges.foreach_get('is_loose', loose)
        if loose.any() or (len(mesh.vertices) and not len(mesh.polygons)):
            tables[obj] = json.dumps([list(edge.vertices) for edge in mesh.edges],
                                     separators=(',', ':'))
    return tables


def execute(payload: dict) -> dict:
    t0 = time.time()
    import bpy

    params = payload.get('parameters', {})
    abc_path = _resolve_abc_path(payload, params)
    cache_group_name = params.get('cache_group') or 'cache'

    if not abc_path:
        return make_receipt('blender_export_abc', 'ERROR', t0,
                            error='无法确定输出路径: abc_path 为空，且无法从任务沙盒推导 .info 目录')

    if is_protected_path(abc_path):
        return make_receipt('blender_export_abc', 'BLOCKED', t0,
                            error=f'输出路径 "{abc_path}" 位于只读/受保护区域，禁止写入。')

    abc_name = os.path.basename(abc_path)
    blender_obj_name = cache_group_name.split('|')[-1]
    cache_grp = bpy.data.objects.get(blender_obj_name)
    if not cache_grp:
        objs = [o.name for o in bpy.data.objects][:20]
        return make_receipt('blender_export_abc', 'ERROR', t0,
                            error=f"场景中未找到 '{cache_group_name}' 组。当前场景对象: {objs}, filepath: {bpy.data.filepath}")

    export_objects = [cache_grp, *cache_grp.children_recursive]
    warnings = _source_mesh_warnings(export_objects)
    edge_tables = _explicit_edge_tables(export_objects)
    summary_suffix = f'，源网格警告 {len(warnings)} 项' if warnings else ''

    target = Path(abc_path).resolve()
    layer = bpy.context.view_layer
    if bpy.context.mode != 'OBJECT':
        return make_receipt('blender_export_abc', 'BLOCKED', t0, error='Alembic export requires Object mode')
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=target.parent) as temporary:
            archive = Path(temporary) / 'export.abc'
            with ExitStack() as restore:
                selected = {obj for obj in layer.objects if obj.select_get(view_layer=layer)}
                restore.callback(_restore_selection, layer, selected, layer.objects.active)
                for obj in export_objects:
                    _temporary_attr(restore, obj, 'hide_viewport', False)
                    _temporary_attr(restore, obj, 'hide_render', False)
                    _temporary_attr(restore, obj, 'hide_select', False)
                layer.update()
                for obj in export_objects:
                    if layer.objects.get(obj.name) != obj:
                        raise ValueError(f'Export object outside current view layer: {obj.name}')
                    if obj.hide_get(view_layer=layer):
                        restore.callback(obj.hide_set, True, view_layer=layer)
                        obj.hide_set(False, view_layer=layer)
                    if obj.type == 'MESH':
                        for mod in obj.modifiers:
                            _temporary_attr(restore, mod, 'show_viewport', False)
                            _temporary_attr(restore, mod, 'show_render', False)
                wanted = set(export_objects)
                for obj in layer.objects:
                    if obj.select_get(view_layer=layer) != (obj in wanted):
                        obj.select_set(obj in wanted, view_layer=layer)
                if {obj for obj in layer.objects if obj.select_get(view_layer=layer)} != wanted:
                    raise ValueError('Unable to select the complete Alembic export scope')
                if params.get('preserve_generated_normals', False):
                    _store_generated_normals(export_objects, restore)
                edge_key = 'cgiSourceMeshEdgesV1'
                for obj, table in edge_tables.items():
                    if edge_key in obj:
                        restore.callback(obj.__setitem__, edge_key, obj[edge_key])
                    else:
                        restore.callback(obj.__delitem__, edge_key)
                    obj[edge_key] = table
                status = bpy.ops.wm.alembic_export(
                    filepath=str(archive), start=1, end=1, selected=True, flatten=False,
                    global_scale=100.0, uvs=True, normals=True, face_sets=False,
                    export_custom_properties=True, as_background_job=False, evaluation_mode='VIEWPORT')
                if 'FINISHED' not in status or not archive.is_file() or not archive.stat().st_size:
                    raise RuntimeError(f'Alembic export did not produce an archive: {status}')
            os.replace(archive, target)
    except Exception as exc:
        return make_receipt('blender_export_abc', 'ERROR', t0, summary_input=abc_name, error=str(exc))

    mesh_count = sum(1 for o in export_objects if o.type == 'MESH')

    return make_receipt(
        api_id='blender_export_abc',
        status='SUCCESS',
        start_time=t0,
        summary_input=abc_name,
        summary_action='Blender ABC 导出' + summary_suffix,
        summary_count=mesh_count,
        summary_label='mesh',
        items=warnings,
        output={
            'output_path': abc_path,
            'source_warnings': warnings,
            'result': {
                'abc_path': abc_path,
                'mesh_count': mesh_count,
                'cache_group': cache_group_name,
            },
        },
    )
