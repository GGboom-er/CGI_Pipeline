"""Resolve direct guide-to-generated-curve preview relationships from Geometry Nodes."""


def _source(socket):
    while socket and socket.is_linked:
        link = next((link for link in socket.links if link.is_valid and not link.is_muted), None)
        if link is None:
            return None
        if link.from_node.type != 'REROUTE':
            return link
        socket = link.from_node.inputs[0]
    return None


def _modifier_value(modifier, socket):
    link = _source(socket)
    if link is None:
        return getattr(socket, 'default_value', None) if not socket.is_linked else None
    if link.from_node.type == 'GROUP_INPUT':
        key = link.from_socket.identifier
        if key in modifier:
            return modifier[key]
        interface = modifier.node_group.interface.items_tree
        declared = next((item for item in interface if getattr(item, 'identifier', None) == key), None)
        return getattr(declared, 'default_value', None)
    return None


def _output_geometry(modifier):
    output = next((node for node in modifier.node_group.nodes
                   if node.type == 'GROUP_OUTPUT' and node.is_active_output), None)
    if output is not None:
        return next((socket for socket in output.inputs if socket.type == 'GEOMETRY'), None)
    return None


def _geometry_objects(modifier):
    """Find Object Info geometry feeding the active output of this modifier."""
    pending = [_output_geometry(modifier)]
    seen = set()
    while pending:
        link = _source(pending.pop())
        if not link:
            continue
        node = link.from_node
        pointer = node.as_pointer()
        if pointer in seen:
            continue
        seen.add(pointer)
        if node.bl_idname == 'GeometryNodeObjectInfo' and link.from_socket.name == 'Geometry':
            obj = _modifier_value(modifier, node.inputs['Object'])
            if obj is not None:
                yield obj
        pending.extend(socket for socket in node.inputs if socket.type == 'GEOMETRY'
                       and socket.enabled and socket.is_linked)


def _terminal_material(modifier):
    link = _source(_output_geometry(modifier))
    if not link or link.from_node.bl_idname != 'GeometryNodeSetMaterial':
        return None
    node = link.from_node
    selection = node.inputs['Selection']
    if selection.is_linked or not selection.default_value:
        return None
    return _modifier_value(modifier, node.inputs['Material'])


def find_generated_preview_materials(export_objects, scene_objects):
    """Map hidden exported guide meshes to an explicit visible hair material."""
    guides = {obj for obj in export_objects if obj.type == 'MESH'
              and obj.hide_render and not obj.visible_get()}
    if not guides:
        return {}
    candidates = {}
    for obj in scene_objects:
        if obj.type not in {'CURVE', 'CURVES'} or obj.hide_render or not obj.visible_get():
            continue
        modifiers = [mod for mod in obj.modifiers if mod.show_render and mod.show_viewport]
        nodes = [mod for mod in modifiers if mod.type == 'NODES' and mod.node_group]
        linked_guides = {guide for mod in nodes for guide in _geometry_objects(mod) if guide in guides}
        if not linked_guides:
            continue
        material = _terminal_material(nodes[-1]) if modifiers[-1] == nodes[-1] else None
        if material is None:
            raise ValueError(f'{obj.name}：可见发束输出未能确认统一材质。驱动片：'
                             + ', '.join(sorted(guide.name for guide in linked_guides)))
        for guide in linked_guides:
            candidates.setdefault(guide, {}).setdefault(material, []).append(obj.name)

    results = {}
    for guide, materials in candidates.items():
        if len(materials) != 1:
            raise ValueError(f'{guide.name}：对应可见发束有多套输出材质，需确认预览底色：'
                             + ', '.join(sorted(material.name for material in materials)))
        material, producers = next(iter(materials.items()))
        results[guide] = (material, sorted(producers))
    return results
