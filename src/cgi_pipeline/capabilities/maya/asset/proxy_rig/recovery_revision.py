"""Explicit recovery of retained scalar consumers; native guarded revision."""
import copy
import json
from pathlib import Path
from . import finalize, safety


def load(context):
    import maya.cmds as cmds
    root=Path(context['run_dir'])
    filename='finalized_de5c36437c93.json' if context['asset_name']=='yuRongWang' else 'finalized_cd020f6f3966.json'
    build=json.loads((root/'.info/proxy_rig'/filename).read_text(encoding='utf-8'))
    paths=[safety.resolve(cmds,r['result_uuid']) for r in build['outputs']]
    paths += [safety.resolve(cmds,r['uuid']) for r in build['kept']+build['protected']]
    return root,build,paths


def scalar_pairs(cmds,build):
    mappings=[]
    for source in build['binding_inputs']:
        node=safety.resolve(cmds,source['uuid'])
        old=(cmds.ls(cmds.listHistory(node,pruneDagObjects=True) or [],type='blendShape') or [])
        if len(old)!=1:raise ValueError('Expected one source blendShape: '+node)
        rows=[r for r in build['regional_outputs'] if r['source_uuid']==source['uuid']]
        row=max(rows,key=lambda r:(r['blendshape'].get('live_targets',0),r['faces']))
        new=row['blendshape']['node']
        pairs=cmds.listConnections(old[0],s=False,d=True,p=True,c=True) or []
        numeric=[]
        for src,dst in zip(pairs[::2],pairs[1::2]):
            if cmds.getAttr(src,type=True) not in ('double','float','long','short','bool','enum'):continue
            # Only weight channels are transferred, never unrelated numeric settings.
            attr=src.split('.',1)[1]
            canonical=cmds.attributeName(src,long=True)
            if canonical not in ('weight',) and not attr.startswith('weight['):
                aliases=cmds.aliasAttr(old[0],q=True) or []
                if attr not in aliases[::2]:continue
            replacement=new+'.'+attr
            if not cmds.objExists(replacement):raise ValueError('Missing replacement channel: '+replacement)
            numeric.append((src,replacement,dst))
        mappings.append({'source_uuid':source['uuid'],'source':node,'old':old[0],'new':new,'rewire':numeric})
    return mappings


def apply_scalar(cmds,mappings):
    for item in mappings:
        for old,new,destination in item['rewire']:
            cmds.connectAttr(new,destination,force=True)


def migrate_yu(context):
    import maya.cmds as cmds
    root,build,paths=load(context)
    if build['character']!='yuRongWang':raise ValueError('Yu revision only')
    mappings=scalar_pairs(cmds,build)
    baseline=finalize._geometry(cmds,paths)
    connections=finalize._connections(cmds,paths)
    old_native=set()
    for item in mappings:
        old_native.update(n for n in (cmds.listHistory(item['source'],pruneDagObjects=True) or []) if 'geometryFilter' in (cmds.nodeType(n,inherited=True) or []))
    excluded={safety.identity(cmds,n) for n in old_native}
    substitutions={safety.identity(cmds,x['old']):safety.identity(cmds,x['new']) for x in mappings}
    def mapped(plug):
        node,attr=plug.split('.',1)
        return substitutions.get(node,node)+'.'+attr
    expected={k:sorted((a,mapped(b)) for a,b in pairs) for k,pairs in connections.items() if k not in excluded}
    chunk='RecoverProxyScalarConsumers'
    cmds.undoInfo(openChunk=True,chunkName=chunk)
    try:
        apply_scalar(cmds,mappings)
        metadata=[]
        for item in mappings:
            if cmds.objExists(item['old']+'.SHAPESData'):
                candidates=cmds.listConnections(item['old']+'.SHAPESData',s=False,d=True) or []
                for n in candidates:
                    if cmds.nodeType(n)!='network':raise ValueError('Unexpected SHAPES metadata type')
                    if cmds.listConnections(n,s=False,d=True):raise ValueError('SHAPES metadata has consumers')
                    metadata.append(n)
        if metadata:cmds.delete(metadata)
        groups=[]
        for item in mappings:
            groups.extend(cmds.listRelatives(item['source'],parent=True,fullPath=True) or [])
            cmds.delete(item['source'])
        for group in set(groups):
            if not cmds.listRelatives(group,children=True):cmds.delete(group)
        if finalize._geometry(cmds,paths)!=baseline:raise RuntimeError('Delivered geometry changed')
        actual=finalize._connections(cmds,paths)
        if actual!=expected:
            delta={key:{'before':expected.get(key),'after':actual.get(key)} for key in set(expected)|set(actual) if expected.get(key)!=actual.get(key)}
            (root/'revision_connection_difference.json').write_text(json.dumps(delta,indent=2),encoding='utf-8')
            raise RuntimeError('Unexpected native connection change; see revision_connection_difference.json')
        result={'scalar_consumers_rewired':sum(len(x['rewire']) for x in mappings),'mappings':mappings,'removed_metadata':metadata,'deleted_sources':[x['source_uuid'] for x in mappings],'surface_guard':True,'connection_guard':True}
    except Exception:
        cmds.undoInfo(closeChunk=True);cmds.undo();raise
    else:cmds.undoInfo(closeChunk=True)
    updated=copy.deepcopy(build)
    updated['binding_inputs']=[]
    updated['delivery_revision']=result
    (root/'revision_build_pending.json').write_text(json.dumps(updated,ensure_ascii=False),encoding='utf-8')
    (root/'revision_result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    return result


def mesh_fn(node):
    from maya.api import OpenMaya as om
    selected=om.MSelectionList();selected.add(node)
    return om.MFnMesh(selected.getDagPath(0))


def points(node):
    from maya.api import OpenMaya as om
    return mesh_fn(node).getPoints(om.MSpace.kWorld)


def error(a,b):
    if len(a)!=len(b):raise ValueError('Vertex count changed')
    return max(((x-y).length() for x,y in zip(a,b)),default=0.)


def redirect_wrap(cmds,build):
    """Keep the native wrap, with the unchanged indexed head as its driver."""
    from maya.api import OpenMaya as om
    row=next(r for r in build['regional_outputs'] if r['blendshape'].get('live_targets'))
    head=safety.resolve(cmds,row['result_uuid'])
    shape=(cmds.listRelatives(head,shapes=True,noIntermediate=True,fullPath=True,type='mesh') or [])[0]
    old_driver=cmds.listConnections('wrap1.driverPoints[0]',s=True,d=False,p=True)[0]
    old_base=cmds.listConnections('wrap1.basePoints[0]',s=True,d=False,p=True)[0]
    base_parent=(cmds.listRelatives(old_base.split('.')[0],parent=True,fullPath=True) or [])[0]
    original=safety.resolve(cmds,row['source_uuid'])
    original_shape=(cmds.listRelatives(original,shapes=True,noIntermediate=True,fullPath=True,type='mesh') or [])[0]
    source_points=points(original_shape)
    head_points=points(shape)
    ids=row['source_vertex_ids']
    correspondence=error(head_points,[source_points[i] for i in ids])
    if correspondence>1e-7:raise ValueError('Current head correspondence is not intact')
    base_points=points(old_base.split('.')[0])
    if len(base_points)!=len(source_points):raise ValueError('Original wrap base topology differs')
    counts,indices=mesh_fn(shape).getVertices()
    parent=(cmds.listRelatives(base_parent,parent=True,fullPath=True) or [])[0]
    base=cmds.createNode('transform',name='pengMoWang_head_wrapBase',parent=parent)
    base=cmds.ls(base,long=True)[0]
    selected=om.MSelectionList();selected.add(base);dag=selected.getDagPath(0)
    inverse=dag.inclusiveMatrixInverse()
    newfn=om.MFnMesh()
    newfn.create([base_points[i]*inverse for i in ids],counts,indices,parent=dag.node())
    new_shape=cmds.listRelatives(base,shapes=True,fullPath=True,type='mesh')[0]
    cmds.setAttr(base+'.visibility',False)
    cmds.connectAttr(shape+'.worldMesh[0]','wrap1.driverPoints[0]',force=True)
    cmds.connectAttr(new_shape+'.worldMesh[0]','wrap1.basePoints[0]',force=True)
    attributes=[]
    for attr in ('dropoff','smoothness','inflType'):
        old=original+'.'+attr;new=head+'.'+attr
        if cmds.objExists(new):raise ValueError('Wrap driver attribute already exists: '+new)
        cmds.addAttr(head,longName=attr,attributeType=cmds.getAttr(old,type=True))
        cmds.setAttr(new,cmds.getAttr(old))
        cmds.connectAttr(new,'wrap1.'+attr+'[0]',force=True)
        attributes.append({'old':old,'new':new,'value':cmds.getAttr(new)})
    cmds.dgdirty('wrap1')
    return {'node':'wrap1','driver':shape,'base':new_shape,'old_driver':old_driver,'old_base':old_base,
            'old_base_parent':base_parent,'vertices_before':len(source_points),'vertices_after':len(ids),
            'current_correspondence_error':correspondence,'attributes':attributes}


def probe_peng_wrap(context):
    import maya.cmds as cmds
    root,build,paths=load(context)
    baseline={path:points(path) for path in paths}
    wrapped=points('M_Head_brw_locShape')
    cmds.undoInfo(openChunk=True,chunkName='ProbeProxyWrapMigration')
    try:
        wrap=redirect_wrap(cmds,build)
        wrap['wrapped_shape_error']=error(wrapped,points('M_Head_brw_locShape'))
        wrap['output_errors']={path:error(old,points(path)) for path,old in baseline.items()}
        wrap['maximum_output_error']=max(wrap['output_errors'].values())
    finally:
        cmds.undoInfo(closeChunk=True);cmds.undo()
    wrap['probe_undone']=True
    wrap['restored_output_error']=max(error(old,points(path)) for path,old in baseline.items())
    (root/'revision_wrap_probe.json').write_text(json.dumps(wrap,ensure_ascii=False,indent=2),encoding='utf-8')
    return wrap


def sample_revision(context,stage):
    """Repeat the same bounded binding stimuli on the saved pre/post scenes."""
    import maya.cmds as cmds
    import numpy as np
    root,build,paths=load(context)
    if build['character']=='pengMoWang':paths.append(cmds.ls('M_Head_brw_loc',long=True)[0])
    plan_path=root/'revision_scalar_plan.json'
    if stage=='before':
        mappings=scalar_pairs(cmds,build)
        plan_path.write_text(json.dumps(mappings,ensure_ascii=False,indent=2),encoding='utf-8')
    else:mappings=json.loads(plan_path.read_text(encoding='utf-8'))
    captures={};metadata={}
    baseline=finalize._geometry(cmds,paths)
    def capture(label):
        for i,path in enumerate(paths):
            captures[label+'_'+str(i)]=np.asarray([(p.x,p.y,p.z) for p in points(path)],dtype=np.float64)
    capture('rest')
    cases=['head','combination']
    for case in cases:
        cmds.undoInfo(openChunk=True,chunkName='ProxyRevisionBindingSample')
        try:
            if case=='head':
                control=(cmds.ls('FKHead_M',long=True) or [])[0]+'.rotateY'
                if not cmds.getAttr(control,settable=True):raise ValueError('Head rotation not editable')
                cmds.setAttr(control,cmds.getAttr(control)+12.)
                metadata[case]={'control':control,'offset':12.}
            else:
                plugs=[]
                for row in mappings:
                    chosen=list(dict.fromkeys(pair[1] for pair in row['rewire']))[:2]
                    for i,new in enumerate(chosen):
                        attr=new.split('.',1)[1]
                        for plug in [row['old']+'.'+attr,new]:
                            if not cmds.objExists(plug):continue
                            for src in cmds.listConnections(plug,s=True,d=False,p=True) or []:
                                cmds.disconnectAttr(src,plug)
                            cmds.setAttr(plug,[.35,.6][i])
                            plugs.append(plug)
                metadata[case]={'plugs':plugs}
            capture(case)
        finally:
            cmds.undoInfo(closeChunk=True);cmds.undo()
        restored=max(float(np.linalg.norm(np.asarray([(p.x,p.y,p.z) for p in points(path)])-captures['rest_'+str(i)],axis=1).max(initial=0.)) for i,path in enumerate(paths))
        metadata[case]['restoration_error']=restored
        if restored>0.0001221:
            (root/'revision_sample_restore_failure.json').write_text(json.dumps({'case':case,'maximum_error':restored,'head_ry':cmds.getAttr('FKHead_M.rotateY')},indent=2),encoding='utf-8')
            raise RuntimeError('Binding probe did not restore neutral outputs')
    np.savez_compressed(str(root/('revision_samples_'+stage+'.npz')),**captures)
    result={'stage':stage,'scene':cmds.file(q=True,sn=True),'paths':paths,'cases':metadata,'restored':True}
    if stage=='after':
        with np.load(str(root/'revision_samples_before.npz'),allow_pickle=False) as prior:
            differences={key:float(np.linalg.norm(value-prior[key],axis=1).max(initial=0.)) for key,value in captures.items()}
            result['maximum_difference']=max(differences.values())
            result['differences']=differences
            result['stimulus_motion']={case:max(float(np.linalg.norm(prior[case+'_'+str(i)]-prior['rest_'+str(i)],axis=1).max(initial=0.)) for i in range(len(paths))) for case in cases}
            result['passed']=result['maximum_difference']<=0.0001221
    (root/('revision_samples_'+stage+'.json')).write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    return {k:v for k,v in result.items() if k not in ('differences','paths','cases')}


def migrate_peng(context):
    import maya.cmds as cmds
    root,build,paths=load(context)
    if build['character']!='pengMoWang':raise ValueError('Peng revision only')
    mappings=scalar_pairs(cmds,build)
    baseline={path:points(path) for path in paths}
    wrapped=points('M_Head_brw_locShape')
    connections=finalize._connections(cmds,paths)
    excluded=set()
    for item in mappings:
        excluded.update(safety.identity(cmds,n) for n in (cmds.listHistory(item['source'],pruneDagObjects=True) or []) if 'geometryFilter' in (cmds.nodeType(n,inherited=True) or []))
    substitutions={safety.identity(cmds,x['old']):safety.identity(cmds,x['new']) for x in mappings}
    chunk='RecoverProxyWrapAndScalarConsumers'
    cmds.undoInfo(openChunk=True,chunkName=chunk)
    try:
        apply_scalar(cmds,mappings)
        wrap=redirect_wrap(cmds,build)
        substitutions[safety.identity(cmds,wrap['old_driver'].split('.')[0])]=safety.identity(cmds,wrap['driver'])
        substitutions[safety.identity(cmds,wrap['old_base'].split('.')[0])]=safety.identity(cmds,wrap['base'])
        for attr in wrap['attributes']:
            substitutions[safety.identity(cmds,attr['old'].split('.')[0])]=safety.identity(cmds,attr['new'].split('.')[0])
        def mapped(plug):
            node,attr=plug.split('.',1)
            return substitutions.get(node,node)+'.'+attr
        expected={k:sorted((a,mapped(b)) for a,b in pairs) for k,pairs in connections.items() if k not in excluded}
        # All remaining non-membership source consumers must have been moved.
        for item in mappings:
            for shape in cmds.listRelatives(item['source'],shapes=True,noIntermediate=True,fullPath=True) or []:
                targets=cmds.listConnections(shape,s=False,d=True) or []
                if any(cmds.nodeType(n) not in ('objectSet','shadingEngine','displayLayer') for n in targets):
                    raise ValueError('Unmigrated geometry consumer: '+shape)
        groups=[]
        for item in mappings:
            groups.extend(cmds.listRelatives(item['source'],parent=True,fullPath=True) or [])
            cmds.delete(item['source'])
        for group in set(groups):
            if cmds.listRelatives(group,children=True):raise ValueError('Unexpected retained source in group')
            cmds.delete(group)
        base=wrap['old_base_parent']
        base_shape=cmds.listRelatives(base,shapes=True,noIntermediate=True,fullPath=True) or []
        for shape in base_shape:
            if any(cmds.nodeType(n) not in ('objectSet','shadingEngine','displayLayer') for n in cmds.listConnections(shape,s=False,d=True) or []):
                raise ValueError('Original wrap base still has an effective consumer')
        cmds.delete(base)
        errors={path:error(old,points(path)) for path,old in baseline.items()}
        wrap_error=error(wrapped,points('M_Head_brw_locShape'))
        if max(errors.values())>0.0001221 or wrap_error>0.0001221:raise RuntimeError('Migration changed evaluated output')
        actual=finalize._connections(cmds,paths)
        if actual!=expected:
            delta={key:{'before':expected.get(key),'after':actual.get(key)} for key in set(expected)|set(actual) if expected.get(key)!=actual.get(key)}
            (root/'revision_connection_difference.json').write_text(json.dumps(delta,indent=2),encoding='utf-8')
            raise RuntimeError('Unexpected native connection change; see revision_connection_difference.json')
        result={'scalar_consumers_rewired':sum(len(x['rewire']) for x in mappings),'mappings':mappings,
                'deleted_sources':[x['source_uuid'] for x in mappings],'wrap':wrap,'wrap_error':wrap_error,
                'maximum_output_error':max(errors.values()),'surface_guard':True,'connection_guard':True,
                'proxy_visibility':{'plug':'Visibility_ctrl.proxy_mesh_vis','before':cmds.getAttr('Visibility_ctrl.proxy_mesh_vis'),'after':False}}
        if not cmds.getAttr('Visibility_ctrl.proxy_mesh_vis',settable=True):raise ValueError('Proxy visibility not editable')
        cmds.setAttr('Visibility_ctrl.proxy_mesh_vis',False)
    except Exception:
        cmds.undoInfo(closeChunk=True);cmds.undo();raise
    else:cmds.undoInfo(closeChunk=True)
    updated=copy.deepcopy(build)
    updated['binding_inputs']=[]
    updated['delivery_revision']=result
    (root/'revision_build_pending.json').write_text(json.dumps(updated,ensure_ascii=False),encoding='utf-8')
    (root/'revision_result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    return result
