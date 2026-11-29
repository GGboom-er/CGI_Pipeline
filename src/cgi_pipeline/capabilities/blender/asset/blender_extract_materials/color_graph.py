"""Capture the supported upstream Blender color DAG, including scalar mask branches."""


def _uv_mapping(socket, stack, owner):
    from mathutils import Euler, Vector

    uv_names = set()

    def evaluate(sock, groups, uv):
        if not sock.links:
            value = sock.default_value
            return Vector(value) if hasattr(value, '__len__') else float(value)
        link = sock.links[0]
        node, output = link.from_node, link.from_socket
        if node.type in ('GROUP', 'GROUP_INPUT'):
            inner, enclosing = owner._group_link(node, output, groups)
            if inner is None:
                raise ValueError(f'无法解析 UV 节点组 {node.name}')
            return evaluate(inner, enclosing, uv)

        def read(key):
            return evaluate(node.inputs[key], groups, uv)

        if node.type == 'UVMAP' and not node.from_instancer:
            if node.uv_map:
                uv_names.add(node.uv_map)
            return uv
        if node.type == 'TEX_COORD' and output.name == 'UV' and not node.from_instancer:
            return uv
        if node.type == 'REROUTE':
            return read(0)
        if node.type == 'COMBXYZ':
            return Vector(tuple(read(axis) for axis in 'XYZ'))
        if node.type == 'VALUE':
            return float(output.default_value)
        if node.type == 'MATH' and node.operation in ('MULTIPLY', 'DIVIDE'):
            a, b = read(0), read(1)
            value = a * b if node.operation == 'MULTIPLY' else a / b if b else 0.0
            return min(max(value, 0.0), 1.0) if node.use_clamp else value
        if node.type == 'MAPPING' and node.vector_type in ('POINT', 'TEXTURE', 'VECTOR'):
            vector = read('Vector')
            rotation = Euler(read('Rotation')).to_matrix()
            scale = read('Scale')
            location = read('Location')
            if node.vector_type == 'TEXTURE':
                if not all(scale):
                    raise ValueError(f'UV 贴图变换包含零缩放 {node.name}')
                point = rotation.transposed() @ (vector - location)
                return Vector(tuple(a / b for a, b in zip(point, scale)))
            point = rotation @ Vector(tuple(a * b for a, b in zip(vector, scale)))
            return point if node.vector_type == 'VECTOR' else point + location
        raise ValueError(f'不支持 UV 节点 {node.name} ({node.type})')

    def sample(u, v):
        return evaluate(socket, stack, Vector((u, v, 0.0)))

    origin = sample(0.0, 0.0)
    x_axis = sample(1.0, 0.0) - origin
    y_axis = sample(0.0, 1.0) - origin
    for u, v in ((.25, .75), (.7, .3), (1.0, 1.0), (-.25, 1.5)):
        if (sample(u, v) - (origin + u * x_axis + v * y_axis)).length > 1e-5:
            raise ValueError('无法迁移非仿射 UV 运算')
    return [[x_axis[i], y_axis[i], origin[i]] for i in range(2)], sorted(uv_names)


def capture(socket, stack, owner):
    nodes = {}
    keys = {}

    def source(sock, groups):
        if not sock.links:
            v = sock.default_value
            return list(v)[:3] if hasattr(v, '__len__') else float(v)
        link = sock.links[0]
        node, out = link.from_node, link.from_socket
        if node.type in ('GROUP', 'GROUP_INPUT'):
            inner, groups = owner._group_link(node, out, groups)
            if inner is None:
                raise ValueError('unresolved group interface')
            return source(inner, groups)
        if node.type == 'REROUTE':
            return source(node.inputs[0], groups)
        if node.type in ('RGB','VALUE'):
            val = out.default_value
            return list(val)[:3] if node.type=='RGB' else float(val)
        key = (tuple(g.as_pointer() for g in groups), node.as_pointer())
        if key in keys:
            return {'ref': keys[key], 'output': out.name}
        idx = str(len(keys))
        keys[key] = idx
        n = {'kind': node.type, 'name': node.name}
        read = lambda name: source(node.inputs[name], groups)
        if node.type == 'TEX_IMAGE':
            image = node.image
            if not image or node.projection != 'FLAT' or node.extension not in ('REPEAT', 'CLIP') or node.interpolation != 'Linear':
                raise ValueError('unsupported image projection or sampling')
            if image.source not in ('FILE', 'TILED') or image.packed_files:
                raise ValueError(f'图像 {image.name} 需要已发布的独立文件')
            details = {}
            path = owner._get_image_path(image, details)
            n['texture'] = dict(type='texture', path=path, is_udim=image.source=='TILED',
                                udim_tiles=[t.number for t in image.tiles], **details)
            n['space'] = image.colorspace_settings.name
            n['wrap'] = node.extension == 'REPEAT'
            if n['space'] not in ('sRGB','Non-Color','Raw'):
                raise ValueError('unsupported image space '+n['space'])
            vec = node.inputs['Vector']
            if vec.links:
                uv_matrix, uv_names = _uv_mapping(vec, groups, owner)
                if uv_names:
                    n['uv_names'] = uv_names
                identity = [[1., 0., 0.], [0., 1., 0.]]
                if uv_matrix != identity:
                    if n['texture']['is_udim']:
                        raise ValueError('transformed tiled input')
                    n['uv_matrix'] = uv_matrix
        elif node.type in ('MIX','MIX_RGB'):
            n['mode'] = node.blend_type
            if n['mode'] not in ('MIX','SOFT_LIGHT','MULTIPLY','ADD') or getattr(node,'data_type','RGBA') != 'RGBA':
                raise ValueError('unsupported mix '+n['mode'])
            for field, names in [('a',('A','Color1')),('b',('B','Color2')),('fac',('Factor','Fac'))]:
                n[field] = source(owner._active_input(node,*names), groups)
            n['clamp_factor'] = getattr(node,'clamp_factor',True)
            n['clamp_result'] = getattr(node,'clamp_result',getattr(node,'use_clamp',False))
        elif node.type == 'INVERT':
            n['Color'] = read('Color')
            factor = owner._active_input(node, 'Factor', 'Fac')
            n['Fac'] = source(factor, groups)
        elif node.type == 'HUE_SAT':
            for k in ('Hue','Saturation','Value','Fac','Color'):
                n[k] = read(k)
        elif node.type == 'SEPARATE_COLOR' and node.mode == 'RGB':
            n['Color'] = read('Color')
        elif node.type == 'VALTORGB' and node.color_ramp.color_mode=='RGB' and node.color_ramp.interpolation in ('LINEAR','CONSTANT'):
            n['Fac'] = read('Fac')
            n['ramp'] = [[e.position,list(e.color)] for e in node.color_ramp.elements]
            n['linear'] = node.color_ramp.interpolation=='LINEAR'
        elif node.type == 'CURVE_RGB':
            m = node.mapping
            if list(m.black_level)!=[0,0,0] or list(m.white_level)!=[1,1,1]:
                raise ValueError('non-default curve normalization')
            m.initialize()
            n['Fac'], n['Color'] = read('Fac'), read('Color')
            n['curves'] = [[m.evaluate(c,i/256) for i in range(257)] for c in m.curves]
            n['points'] = [[[p.location.x,p.location.y,p.handle_type] for p in c.points] for c in m.curves]
        else:
            raise ValueError('unsupported node '+node.type)
        nodes[idx] = n
        return {'ref':idx,'output':out.name}

    root = source(socket,stack)
    return {'type':'graph','root':root,'nodes':nodes}
