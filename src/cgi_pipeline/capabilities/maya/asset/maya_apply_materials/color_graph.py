"""Build editable Maya DG networks for Blender's scene-linear color operations."""
import math

import maya.cmds as cmds

# Linear sRGB <-> ACEScg, including the D65 to D60 white-point adaptation.
_TO_ACES = ((.6130974,.3395231,.0473795),(.0701937,.9163539,.0134524),(.0206156,.1095698,.8698146))
_FROM_ACES = ((1.7048587,-.6217160,-.0831427),(-.1300768,1.1407358,-.0106590),(-.0239641,-.1289755,1.1529396))


def _place_texture(node, data):
    matrix = data.get('uv_matrix')
    if matrix:
        (a, b, u), (c, d, v) = matrix
        scale_u = math.hypot(a, c)
        if scale_u <= 1e-8:
            raise ValueError('UV placement has zero U scale')
        cos, sin = a / scale_u, c / scale_u
        scale_v = cos * d - sin * b
        if (scale_v <= 1e-8 or not math.isclose(b, -sin * scale_v, abs_tol=1e-5)
                or not math.isclose(d, cos * scale_v, abs_tol=1e-5)):
            raise ValueError('UV placement cannot represent shear, reflection or zero V scale')
        # Maya evaluates rotateUV around (.5,.5) after repeat and offset.
        offset_u = .5 + cos * (u - .5) + sin * (v - .5)
        offset_v = .5 - sin * (u - .5) + cos * (v - .5)
        cmds.setAttr(node + '.repeatUV', scale_u, scale_v, type='float2')
        cmds.setAttr(node + '.offset', offset_u, offset_v, type='float2')
        cmds.setAttr(node + '.rotateUV', math.degrees(math.atan2(sin, cos)))
    else:
        cmds.setAttr(node + '.repeatUV', *data.get('repeat', (1, 1)), type='float2')
        cmds.setAttr(node + '.offset', *data.get('offset', (0, 0)), type='float2')
    if not data.get('wrap', True):
        cmds.setAttr(node + '.wrapU', False)
        cmds.setAttr(node + '.wrapV', False)


def build(graph, prefix, make_file, *, result_mode='color', gain=1.0):
    outputs = {}
    label = prefix
    working = cmds.colorManagementPrefs(q=True,renderingSpaceName=True)
    aces = working == 'ACEScg'
    if not aces and not any(x in working.lower() for x in ('709','linear srgb','linear s-rgb')):
        raise ValueError('Unsupported Maya rendering space for Blender color graph: '+working)

    def utility(kind, suffix):
        return cmds.shadingNode(kind,asUtility=True,name=label+'_'+suffix)

    def feed(plug, value):
        if isinstance(value,str):
            cmds.connectAttr(value,plug,force=True)
        elif isinstance(value,(list,tuple)):
            cmds.setAttr(plug,*value,type=cmds.getAttr(plug,type=True))
        else:
            cmds.setAttr(plug,value)

    def children(plug):
        node, attr = plug.split('.',1)
        return [node+'.'+a for a in cmds.attributeQuery(attr,node=node,listChildren=True) or []]

    def vector(value):
        if isinstance(value,(tuple,list)): return value
        if not isinstance(value,str): return [value]*3
        if children(value): return value
        n=utility('multiplyDivide','broadcast')
        for axis in 'XYZ': feed(n+'.input1'+axis,value)
        return n+'.output'

    def scalar(value):
        if isinstance(value,(list,tuple)):
            return sum(w*c for w,c in zip((.2126,.7152,.0722),value))
        if not isinstance(value,str): return value
        if not children(value): return value
        n=utility('vectorProduct','luma')
        cmds.setAttr(n+'.operation',1)
        feed(n+'.input1',value)
        feed(n+'.input2',[.2126,.7152,.0722])
        return n+'.outputX'

    def product(a,b,suffix):
        n=utility('multiplyDivide',suffix)
        feed(n+'.input1',vector(a))
        feed(n+'.input2',vector(b))
        return n+'.output'

    def reverse(a):
        n=utility('reverse','complement')
        feed(n+'.input',vector(a))
        return n+'.output'

    def add(a,b,suffix):
        n=utility('plusMinusAverage',suffix)
        feed(n+'.input3D[0]',vector(a))
        feed(n+'.input3D[1]',vector(b))
        return n+'.output3D'

    def blend(a,b,f,suffix):
        n=utility('blendColors',suffix)
        feed(n+'.color2',vector(a))
        feed(n+'.color1',vector(b))
        feed(n+'.blender',scalar(f))
        return n+'.output'

    def clip(a):
        n=utility('clamp','clamp')
        feed(n+'.max',[1,1,1])
        feed(n+'.input',vector(a))
        return n+'.output'

    def matrix(a, rows, suffix):
        result=utility('multiplyDivide',suffix)
        for axis,row in zip('XYZ',rows):
            dot=utility('vectorProduct',suffix+axis)
            cmds.setAttr(dot+'.operation',1)
            feed(dot+'.input1',a)
            feed(dot+'.input2',row)
            feed(result+'.input1'+axis,dot+'.outputX')
        return result+'.output'

    def get(value):
        if not isinstance(value,dict): return value
        return outputs[value['ref']][value['output']]

    def remap(color, curves, suffix):
        node=utility('remapColor',suffix)
        feed(node+'.color',vector(color))
        for attr,table in zip(('red','green','blue'),curves):
            # Compress linear runs but retain the Blender LUT shape to 1e-5.
            indices={0,len(table)-1}
            pending=[(0,len(table)-1)]
            while pending:
                lo,hi=pending.pop()
                if hi-lo<=1: continue
                error,pos=max((abs(table[i]-(table[lo]+(i-lo)*(table[hi]-table[lo])/(hi-lo))),i) for i in range(lo+1,hi))
                if error>1e-5:
                    indices.add(pos)
                    pending.extend(((lo,pos),(pos,hi)))
            for j,i in enumerate(sorted(indices)):
                base=f'{node}.{attr}[{j}].{attr}'
                cmds.setAttr(base+'_Position',i/(len(table)-1))
                cmds.setAttr(base+'_FloatValue',table[i])
                cmds.setAttr(base+'_Interp',1)
        return node+'.outColor'

    # JSON object order is not part of the contract; visit dependencies on demand.
    def visit(idx):
        nonlocal label
        if idx in outputs: return
        data=graph['nodes'][idx]
        for v in data.values():
            if isinstance(v,dict) and 'ref' in v: visit(v['ref'])
        from .maya_apply_materials import _safe_node_name
        label=prefix+'_'+_safe_node_name(data['name'])
        kind=data['kind']
        def val(k): return get(data[k])
        if kind=='TEX_IMAGE':
            tex=data['texture']
            if tex['type']=='solid':
                outputs[idx]={'Color':tex['value'],'Alpha':1.0}
                return
            f=make_file(label,'',tex['path'])
            raw=data['space'] in ('Non-Color','Raw')
            cmds.setAttr(f+'.ignoreColorSpaceFileRules',True)
            cmds.setAttr(f+'.colorSpace','Raw' if raw else 'sRGB',type='string')
            p=cmds.listConnections(f+'.uvCoord',s=True,d=False)[0]
            _place_texture(p, data)
            if not data.get('wrap', True):
                cmds.setAttr(f+'.defaultColor',0.0,0.0,0.0,type='double3')
            a=f+'.outColor'
            outputs[idx]={'Color':matrix(a,_FROM_ACES,'linear709') if aces and not raw else a,'Alpha':f+'.outAlpha'}
            return
        if kind in ('MIX','MIX_RGB'):
            a,b,f=val('a'),val('b'),val('fac')
            f = scalar(f)
            if data['clamp_factor'] and isinstance(f,str): f=children(clip(f))[0]
            elif data['clamp_factor']: f=min(1,max(0,f))
            if data['mode']=='SOFT_LIGHT':
                # A*A + 2*A*(1-A)*B, then interpolate from A by the source factor.
                mask=product(product(a,reverse(a),'midtone'),2,'doubleMidtone')
                b=add(product(a,a,'baseSquared'),product(mask,b,'detail'),'softLight')
            elif data['mode']=='MULTIPLY':
                b=product(a,b,'multiply')
            elif data['mode']=='ADD':
                b=add(a,b,'add')
            out=blend(a,b,f,'factor')
            if data['clamp_result']: out=clip(out)
        elif kind=='INVERT':
            color = val('Color')
            factor = scalar(val('Fac'))
            if factor == 0.0:
                out = vector(color)
            elif factor == 1.0:
                out = reverse(color)
            else:
                out = blend(color, reverse(color), factor, 'invertFactor')
        elif kind=='HUE_SAT':
            a=val('Color')
            hsv=utility('rgbToHsv','rgbToHsv')
            feed(hsv+'.inRgb',vector(a))
            rgb=utility('hsvToRgb','hsvToRgb')
            hue=val('Hue')
            if isinstance(hue,(int,float)) and hue==.5: shifted=hsv+'.outHsvH'
            else:
                # Convert degrees to a turn, offset, and wrap back into [0,360).
                shift=utility('plusMinusAverage','hueOffset')
                feed(shift+'.input1D[0]',hsv+'.outHsvH')
                feed(shift+'.input1D[1]',children(product(scalar(hue),360,'hueDegrees'))[0])
                feed(shift+'.input1D[2]',-180)
                shifted=shift+'.output1D'
                for op,bound,delta in ((4,0,360),(3,360,-360)):
                    adjust=utility('plusMinusAverage','wrappedHue')
                    feed(adjust+'.input1D[0]',shifted)
                    feed(adjust+'.input1D[1]',delta)
                    cond=utility('condition','wrapHue')
                    cmds.setAttr(cond+'.operation',op)
                    feed(cond+'.firstTerm',shifted)
                    feed(cond+'.secondTerm',bound)
                    feed(cond+'.colorIfTrueR',adjust+'.output1D')
                    feed(cond+'.colorIfFalseR',shifted)
                    shifted=cond+'.outColorR'
            feed(rgb+'.inHsvR',shifted)
            sat=product(hsv+'.outHsvS',scalar(val('Saturation')),'saturation')
            feed(rgb+'.inHsvG',children(clip(sat))[0])
            feed(rgb+'.inHsvB',children(product(hsv+'.outHsvV',scalar(val('Value')),'value'))[0])
            out=blend(a,rgb+'.outRgb',val('Fac'),'HSVFactor')
        elif kind=='SEPARATE_COLOR':
            a=vector(val('Color'))
            channels=children(a) if isinstance(a,str) else a
            outputs[idx]=dict(zip(('Red','Green','Blue'),channels))
            return
        elif kind=='VALTORGB':
            n=utility('remapValue','colorRamp')
            feed(n+'.inputValue',scalar(val('Fac')))
            for j,(pos,col) in enumerate(data['ramp']):
                base=f'{n}.color[{j}].color_'
                cmds.setAttr(base+'Position',pos)
                feed(base+'Color',col[:3])
                cmds.setAttr(base+'Interp',int(data['linear']))
            out=n+'.outColor'
        elif kind=='CURVE_RGB':
            a=val('Color')
            tables=data['curves']
            # Blender's Combined curve evaluates before the individual channels.
            out=remap(a,[tables[3]]*3,'combinedCurve')
            if any(abs(y-i/256)>1e-6 for t in tables[:3] for i,y in enumerate(t)):
                out=remap(out,tables[:3],'channelCurves')
            out=blend(a,out,val('Fac'),'curvesFactor')
        else:
            raise ValueError('Unknown graph operation '+kind)
        outputs[idx]={'Color':out,'Result':out}
    if isinstance(graph['root'], dict):
        visit(graph['root']['ref'])
    result = get(graph['root'])
    label = prefix
    if result_mode in ('alpha', 'both'):
        opacity = utility('clamp', 'opacityRange')
        cmds.setAttr(opacity + '.maxR', 1.0)
        feed(opacity + '.inputR', scalar(result))
        if result_mode == 'alpha':
            return opacity + '.outputR'
    out = vector(result)
    if gain != 1.0:
        out = product(out, gain, 'emissionGain')
    if aces:
        out = matrix(out,_TO_ACES,'sceneColor')
    return (opacity + '.outputR', out) if result_mode == 'both' else out
