"""Bounded post-reopen checks for the recovered Proxy implementation."""
import json
from pathlib import Path


def verify(build_path, output_path):
    import maya.cmds as cmds
    from . import inventory, safety
    from ..mesh_reduce import skin
    build=json.loads(Path(build_path).read_text(encoding='utf-8'))
    scene=cmds.file(q=True,sceneName=True)
    if Path(scene).resolve()!=Path(build['output_path']).resolve():
        raise ValueError('Open scene does not match saved build')
    excluded=[safety.resolve(cmds,row['uuid']) for row in build.get('binding_inputs',[])]
    current=inventory.inspect(cmds,project='ysj',cache_group=build['cache_root'],exclude_transforms=excluded)
    outputs=[]
    checks={'output_mesh_count':current['mesh_count']==build['after']['meshes'],
            'output_face_count':current['faces']==build['after']['faces'],
            'deleted_sources_absent':all(not cmds.ls(row['uuid']) for row in build.get('retained_sources',[]))}
    maximum=0
    minimum=None
    max_sum_error=0.0
    for record in build['outputs']:
        node=safety.resolve(cmds,record['result_uuid'])
        shape=(cmds.listRelatives(node,shapes=True,noIntermediate=True,fullPath=True,type='mesh') or [])[0]
        skins=cmds.ls(cmds.listHistory(shape,pruneDagObjects=True) or [],type='skinCluster') or []
        if len(skins)!=1:
            raise ValueError('Delivered output does not have exactly one native skin: '+node)
        data=skin.capture_weights(skins[0],shape)
        counts=[len(row) for row in data['weights']]
        positive=[value for row in data['weights'] for value in row.values()]
        row_max=max(counts,default=0)
        row_min=min(positive,default=0.0)
        row_error=max((abs(sum(row.values())-1.0) for row in data['weights']),default=0.0)
        maximum=max(maximum,row_max)
        minimum=row_min if minimum is None else min(minimum,row_min)
        max_sum_error=max(max_sum_error,row_error)
        outputs.append({'uuid':record['result_uuid'],'path':node,'faces':cmds.polyEvaluate(shape,face=True),
                        'skin':skins[0],'max_influences':row_max,'minimum_positive_weight':row_min,'max_weight_sum_error':row_error})
    checks['processed_skin_weights']=maximum<=build['plan']['weights'].get('max_influences',12) and max_sum_error<=1e-5
    channels=[]
    for row in build.get('regional_outputs',[]):
        mapped=row.get('blendshape',{})
        if mapped.get('node'):
            indices=cmds.getAttr(mapped['node']+'.weight',multiIndices=True) or []
            channels.append({'node':mapped['node'],'expected':mapped['targets'],'actual':len(indices)})
    checks['blendshape_channel_counts']=all(row['expected']==row['actual'] for row in channels)
    checks['data_group_removed']=not cmds.objExists('|Group|Geometry|data')
    checks['construction_history_removed']=all(not cmds.ls(cmds.listHistory(row['path']) or [],type='polyReduce') for row in outputs)
    result={'passed':all(checks.values()),'scene':scene,'checks':checks,'meshes':current['mesh_count'],
            'faces':current['faces'],'outputs':outputs,'blendshape_channels':channels,
            'binding_inputs':build.get('binding_inputs',[]),'max_influences':maximum,
            'minimum_positive_weight':minimum,'max_weight_sum_error':max_sum_error,
            'controller_tags':len(cmds.ls(type='controller') or []),
            'unknown_plugins':cmds.unknownPlugin(q=True,list=True) or [],
            'boundary':'Static geometry, native skin legality, saved identities and BS channel structure. No full animation or performance acceptance.'}
    Path(output_path).write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    return {key:value for key,value in result.items() if key not in {'outputs','binding_inputs'}}
