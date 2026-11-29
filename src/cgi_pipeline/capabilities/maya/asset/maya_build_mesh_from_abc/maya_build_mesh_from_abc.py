# ── PyAlembic → Maya Mesh 纯数据构建 ──

import os
import tempfile
import time
import uuid
import traceback

import maya.cmds as cmds
import maya.api.OpenMaya as om2

from cgi_pipeline.core.receipt import make_receipt
from cgi_pipeline.core.abc_reader import validate_mesh_entry


MAX_DETAIL_ITEMS = 20


def _mesh_with_explicit_edges(points, edges, counts, vertices):
    """Load native .vt/.ed/.fc arrays, including edges outside all polygon loops."""
    oriented_edges = {}
    for index, (a, b) in enumerate(edges):
        if (a, b) in oriented_edges:
            raise ValueError(f'Duplicate source edge: {a}, {b}')
        oriented_edges[a, b] = index
        oriented_edges[b, a] = -index - 1

    # Maya's ASCII reader initializes the Shape's own geometry arrays. No input
    # node is needed; numeric data only, and a unique transform for import.
    name = 'nativeMesh_' + uuid.uuid4().hex
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'geometry.ma')
        with open(path, 'w', encoding='ascii') as stream:
            print('//Maya ASCII scene', file=stream)
            print(f'createNode transform -n "{name}";', file=stream)
            print(f'createNode mesh -n "{name}Shape" -p "{name}";', file=stream)
            for attr, values in (('vt', points), ('ed', [(a, b, 0) for a, b in edges])):
                for start in range(0, len(values), 1000):
                    chunk = values[start:start + 1000]
                    numbers = ' '.join(str(n) for row in chunk for n in row)
                    print(f'setAttr ".{attr}[{start}:{start + len(chunk) - 1}]" {numbers};', file=stream)
            corner = 0
            for start in range(0, len(counts), 500):
                chunk = counts[start:start + 500]
                print(f'setAttr ".fc[{start}:{start + len(chunk) - 1}]" -type "polyFaces"', file=stream)
                for count in chunk:
                    face = vertices[corner:corner + count]
                    corner += count
                    print('f', count, *(oriented_edges[a, b] for a, b in zip(face, face[1:] + face[:1])), file=stream)
                print(';', file=stream)
        cmds.file(path, i=True, type='mayaAscii', namespace=':', ignoreVersion=True)
    selection = om2.MSelectionList()
    selection.add(name + '|' + name + 'Shape')
    fn = om2.MFnMesh(selection.getDagPath(0))
    if (fn.numVertices, fn.numEdges, fn.numPolygons) != (len(points), len(edges), len(counts)):
        raise ValueError('Maya did not retain the supplied vertex, edge and face counts')
    return name, fn


def create_mesh(name, mesh_data, parent_path="", assign_default_material=True):
    """从 mesh_data 字典构建单个 Maya mesh 节点。

    参数:
        name: 目标 transform 名称
        mesh_data: dict，包含 vertices/vert_positions/face_counts/face_indices/u_array/v_array/uv_indices
        parent_path: 父节点 DAG 路径（可选）

    返回:
        tuple: 构建后的节点 fullPath 和非关键警告；无效几何/必要写入失败抛异常。
    """
    validate_mesh_entry(mesh_data, allow_zero_normals=True)
    num_v = mesh_data.get("vertices", 0)
    pos = mesh_data.get("vert_positions", [])
    fc = mesh_data.get("face_counts", [])
    fi = list(mesh_data.get("face_indices", []))
    points = [(pos[i], pos[i + 1], pos[i + 2]) for i in range(0, len(pos), 3)]
    explicit_edges = 'source_edges' in mesh_data or (num_v and not fc)
    if explicit_edges:
        temp_name, fn = _mesh_with_explicit_edges(
            points, mesh_data.get('source_edges', []), fc, fi)
    elif not num_v:
        temp_name = cmds.createNode('transform', name='TEMP_' + name)
        cmds.createNode('mesh', name=name + 'Shape', parent=temp_name)
    else:
        fn = om2.MFnMesh()
        new_obj = fn.create(om2.MFloatPointArray(points), om2.MIntArray(fc), om2.MIntArray(fi))
        temp_name = cmds.rename(om2.MFnDependencyNode(new_obj).name(), "TEMP_" + name)

    warnings = []
    uv_ids = list(mesh_data.get("uv_indices") or [])

    if assign_default_material:
        try:
            cmds.sets(temp_name, edit=True, forceElement="initialShadingGroup")
        except Exception as e:
            warnings.append(f"分配 initialShadingGroup 失败: {e}")

    # UV 写入
    u_arr = mesh_data.get("u_array") or []
    v_arr = mesh_data.get("v_array") or []
    if u_arr and v_arr and uv_ids:
        fn.setUVs(om2.MFloatArray(u_arr), om2.MFloatArray(v_arr), "map1")
        fn.assignUVs(om2.MIntArray(fc), om2.MIntArray(uv_ids), "map1")

    # 与 Maya AbcImport 一致：只消费 reader 已按面序转换的显式 normals。
    # Leave only undefined corners on Maya's generated normal.
    normals_fv = list(mesh_data.get("normals_fv") or [])
    if normals_fv:
        normals = om2.MVectorArray()
        face_ids = om2.MIntArray()
        vertex_ids = om2.MIntArray()
        corner = 0
        for face_id, face_count in enumerate(fc):
            for index in range(corner, corner + face_count):
                xyz = normals_fv[index * 3:index * 3 + 3]
                if any(xyz):
                    normals.append(om2.MVector(*xyz))
                    face_ids.append(face_id)
                    vertex_ids.append(fi[index])
            corner += face_count
        if len(normals):
            fn.setFaceVertexNormals(normals, face_ids, vertex_ids)
        omitted = len(fi) - len(normals)
        if omitted:
            warnings.append(f'{omitted} 个零长度面角法线保留 Maya 自动法线')

    # 放入父层级
    if parent_path:
        temp_name = cmds.parent(temp_name, parent_path, absolute=True)[0]
    final_name = cmds.rename(temp_name, name)

    # 构建 fullPath
    final = f"{parent_path}|{name}" if parent_path else final_name

    # Shape 规范命名
    shapes = cmds.listRelatives(final, shapes=True, fullPath=True) or []
    for sh in shapes:
        sh_short = sh.split("|")[-1]
        ideal_name = f"{name}Shape"
        if sh_short != ideal_name:
            try:
                cmds.rename(sh, ideal_name)
            except Exception as e:
                warnings.append(f"Shape 重命名失败 {sh_short} -> {ideal_name}: {e}")

    return final, warnings


def _ensure_hierarchy(parts, root_group=""):
    """确保 DAG 层级存在，返回最深层的 fullPath。

    参数:
        parts: 层级名称列表，如 ["cache", "grp", "sub_grp"]
        root_group: 可选的顶层根组（替代 parts[0]）
    """
    if not parts:
        return root_group or ""

    def _as_long_path(node):
        matches = cmds.ls(node, long=True) or []
        return matches[0] if matches else node

    if root_group:
        root_name = root_group.rstrip("|").split("|")[-1]
        current = root_group if root_group.startswith("|") else f"|{root_group}"
        if not cmds.objExists(current):
            current = cmds.group(empty=True, name=root_name)
        current = _as_long_path(current)
        if root_name in parts:
            parts = parts[parts.index(root_name) + 1:]
        else:
            parts = parts[1:]
    else:
        current = parts[0]
        if not cmds.objExists(current):
            current = cmds.group(empty=True, name=parts[0])
        current = _as_long_path(current)
        parts = parts[1:]

    for part in parts:
        child_path = f"{current}|{part}"
        if not cmds.objExists(child_path):
            child_path = cmds.group(empty=True, name=part, parent=current)
        current = _as_long_path(child_path)

    return current


def _parse_dag_parts(dag_path):
    """从 DAG 路径解析出层级 parts 和 mesh 名称。

    输入如 "|cache|body_grp|body|bodyShape" 或 "cache|body_grp|body|bodyShape"
    返回: (hierarchy_parts, mesh_name)
        hierarchy_parts = ["cache", "body_grp"]
        mesh_name = "body"
    """
    path = dag_path.strip("|")
    segments = path.split("|")

    # 去掉 Shape 后缀的节点（最后一个通常是 Shape）
    if segments and segments[-1].endswith("Shape"):
        segments = segments[:-1]

    if len(segments) <= 1:
        return [], segments[0] if segments else "mesh"

    return segments[:-1], segments[-1]


def execute(payload: dict) -> dict:
    t0 = time.time()
    try:
        params = payload.get('parameters', {})
        abc_path = params.get('abc_path', '')

        if not abc_path:
            return make_receipt('maya_build_mesh_from_abc', 'ERROR', t0,
                               error='abc_path 参数为空')

        if not os.path.isfile(abc_path):
            return make_receipt('maya_build_mesh_from_abc', 'ERROR', t0,
                               error=f'ABC 文件不存在: {abc_path}')

        mesh_filter = params.get('mesh_filter', None)
        parent_group = params.get('parent_group', '')

        # 读取 ABC 数据
        from cgi_pipeline.core.abc_reader import read_abc_as_info
        info = read_abc_as_info(abc_path, allow_zero_normals=True)
        all_meshes = info.get('meshes', {})

        if not all_meshes:
            return make_receipt('maya_build_mesh_from_abc', 'ERROR', t0,
                               error='ABC 文件中未找到任何 mesh')

        # 过滤
        if mesh_filter:
            filter_set = set(mesh_filter)
            target_meshes = {k: v for k, v in all_meshes.items() if k in filter_set}
        else:
            target_meshes = all_meshes

        # 全部外部几何必须在创建任何层级/mesh 之前通过预检。
        for dag_path, mesh_data in target_meshes.items():
            validate_mesh_entry(mesh_data, allow_zero_normals=True)

        # 构建
        cmds.undoInfo(openChunk=True, chunkName="build_mesh_from_abc")
        built = []
        skipped = []
        items = []
        warnings_by_mesh = {}

        try:
            for dag_path, mesh_data in target_meshes.items():
                hierarchy_parts, mesh_name = _parse_dag_parts(dag_path)

                # 还原层级
                if parent_group:
                    parent_path = _ensure_hierarchy(hierarchy_parts, root_group=parent_group)
                elif hierarchy_parts:
                    parent_path = _ensure_hierarchy(hierarchy_parts)
                else:
                    parent_path = ""

                # 检查同名冲突
                check_path = f"{parent_path}|{mesh_name}" if parent_path else mesh_name
                if cmds.objExists(check_path):
                    skipped.append(mesh_name)
                    continue

                result, build_warnings = create_mesh(
                    mesh_name, mesh_data, parent_path, params.get("assign_default_material", True))
                if result:
                    built.append(result)
                    if build_warnings:
                        warnings_by_mesh[dag_path] = build_warnings
                    if len(items) < MAX_DETAIL_ITEMS:
                        detail = "BUILT; smoothing=" + (
                            "authored_normals" if mesh_data.get('normals_fv') else "generated_normals"
                        )
                        if build_warnings:
                            detail += "; " + "; ".join(build_warnings)
                        items.append({"name": mesh_name, "detail": detail})
        finally:
            cmds.undoInfo(closeChunk=True)

        # 报告
        if skipped and len(items) < MAX_DETAIL_ITEMS:
            for s in skipped[:MAX_DETAIL_ITEMS - len(items)]:
                items.append({"label": s, "status": "SKIPPED (同名已存在)"})

        summary_parts = [f"构建 {len(built)} mesh"]
        if skipped:
            summary_parts.append(f"跳过 {len(skipped)} 同名")

        return make_receipt(
            api_id='maya_build_mesh_from_abc',
            status='SUCCESS',
            start_time=t0,
            summary_input=os.path.basename(abc_path),
            summary_action=', '.join(summary_parts),
            summary_count=len(built),
            summary_label='mesh',
            items=items,
            output={'result': {'built_meshes': built}, 'warnings_by_mesh': warnings_by_mesh},
        )

    except Exception as e:
        return make_receipt(
            api_id='maya_build_mesh_from_abc',
            status='ERROR',
            start_time=t0,
            error=f"执行失败: {str(e)}\n{traceback.format_exc()}"
        )
