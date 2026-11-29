"""Ordered evidence checkpoints and independent saved-scene delivery checks.

This verifies recorded evidence and native facts, not an Agent's visual judgment.
"""
from __future__ import annotations
import hashlib
import json
import time
from pathlib import Path

STAGES=('scope','raw_inventory','preparation','analysis','decisions','build','review','delivery')
LABELS=dict(zip(STAGES,('范围与接入','原始范围记录','准备','分析','原件决策','施工','结果审查','清理交付')))
SKILL=Path(__file__).resolve().parents[6]/'.agents/skills/proxy-rig/SKILL.md'
CHECKS={'native_validation','scene_clean','registered_reopen','old_sources_removed',
        'temporary_groups_removed','no_retained_old_inputs','proxy_controls_classified','proxy_controls_saved_off'}


def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(4*1024*1024),b''):h.update(block)
    return h.hexdigest()


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write(path,data):
    from .safety import managed
    target=managed(path,suffix={'.json'})
    target.parent.mkdir(parents=True,exist_ok=True)
    target.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
    return str(target)


def _receipt_ok(path):
    """Accept actual successful API receipts, including registered JSONL audits."""
    def success(data):
        if not isinstance(data,dict):return False
        params=data.get('input',{}).get('params',{})
        if data.get('status')=='SUCCESS':
            if data.get('api_id')=='maya.asset.proxy_rig' and params.get('mode')=='prepare':return True
            if data.get('api_id')=='maya.asset.maya_master_cleanup' and params.get('profile')=='proxy_authoring':return True
        for key in ('detail','receipt'):
            value=data.get(key)
            if isinstance(value,str):
                try:value=json.loads(value)
                except (ValueError,TypeError):continue
            if success(value):return True
        if any(success(row) for row in data.get('results',[])):return True
        return False
    return any(success(json.loads(line)) for line in Path(path).read_text(encoding='utf-8').splitlines() if line.strip())


def _evidence(stage,path):
    """Check the artifact type; hashes alone cannot turn an arbitrary file into evidence."""
    path=Path(path).resolve()
    if not path.is_file():raise ValueError('Missing evidence: '+str(path))
    if stage=='preparation':
        if not _receipt_ok(path):raise ValueError('Preparation needs a successful API receipt')
    else:
        data=read(path)
        valid={
          'scope':lambda:bool(data.get('source_master',{}).get('path') and data.get('source_scene')),
          'raw_inventory':lambda:bool(data.get('cache_root') and isinstance(data.get('meshes'),list) and data.get('scene_fingerprint')),
          'analysis':lambda:bool(data.get('cache_root') and isinstance(data.get('meshes'),list) and data.get('scene_fingerprint')),
          'decisions':lambda:bool(data.get('scene_fingerprint') and data.get('review_parts') and any(data.get(k) for k in ('reduce_entries','merge_groups','region_entries','keep','protect'))),
          'build':lambda:bool(data.get('outputs') and data.get('output_path') and data.get('before') and data.get('after')),
          'review':lambda:bool(data.get('schema_version')==1 and data.get('reviewed_views') and
              all(data.get('checks',{}).get(key,{}).get('status') in ('pass','na') for key in ('shape','density','consistency','visibility','expression')) and
              data.get('part_decisions') and all(r.get('decision')=='accept' for r in data['part_decisions']) and
              all(r.get('state')=='resolved' for r in data.get('issues',[]))),
          'delivery':lambda:bool(data.get('schema_version')==1 and data.get('producer')=='proxy_rig.delivery_gate.collect' and set(data.get('checks',{}))==CHECKS and all(v is True for v in data['checks'].values())),
        }[stage]()
        if not valid:raise ValueError('Invalid '+stage+' evidence: '+str(path))
    return {'path':str(path),'sha256':sha(path)}


def record_step(path,stage,evidence_paths,*,reuse_reason=''):
    """Append the next checkpoint only. No complete=True or skipped-step shortcut."""
    if stage not in STAGES:raise ValueError('Unknown workflow stage')
    state=read(path) if Path(path).is_file() else {'schema_version':1,'skill_path':str(SKILL),'skill_sha256':sha(SKILL),'stages':[]}
    problems=check_steps(state,complete=False)
    if problems:raise ValueError('; '.join(problems))
    rows=state['stages'];index=len(rows)
    if index>=len(STAGES) or STAGES[index]!=stage:raise ValueError('Next required stage: '+(STAGES[index] if index<len(STAGES) else 'none'))
    if not evidence_paths:raise ValueError('Stage needs real evidence')
    rows.append({'id':stage,'verified_at':time.time(),'evidence':[_evidence(stage,p) for p in evidence_paths],
                 'reuse_reason':reuse_reason})
    write(path,state)
    return state


def check_steps(state,*,complete=True):
    problems=[]
    if state.get('schema_version')!=1:return ['Invalid checkpoint schema']
    if state.get('skill_sha256')!=sha(SKILL):problems.append('Skill changed; checkpoint evidence needs revalidation')
    rows=state.get('stages',[])
    if len(rows)>len(STAGES) or [r.get('id') for r in rows]!=list(STAGES[:len(rows)]):problems.append('Workflow stages skipped, duplicated or out of order')
    if complete and len(rows)!=len(STAGES):problems.append('Missing stages: '+', '.join(STAGES[len(rows):]))
    for row in rows:
        if not row.get('evidence'):problems.append('Missing evidence: '+str(row.get('id')))
        for ref in row.get('evidence',[]):
            try:
                actual=_evidence(row['id'],ref['path'])
                if actual['sha256']!=ref.get('sha256'):problems.append('Evidence changed: '+ref['path'])
            except (ValueError,OSError,KeyError) as exc:problems.append(str(exc))
    # Prevent real but unrelated artifacts from satisfying the ordered list.
    try:
        by={r['id']:read(r['evidence'][0]['path']) for r in rows if r.get('id')!='preparation' and r.get('evidence')}
        scope=by.get('scope',{})
        for stage in ('raw_inventory','analysis'):
            if stage in by and by[stage].get('scene_path')!=scope.get('source_scene'):
                problems.append(stage+' belongs to another source scene')
        if 'analysis' in by and 'decisions' in by and by['analysis']['scene_fingerprint']!=by['decisions']['scene_fingerprint']:
            problems.append('Decisions do not match the analyzed scene')
        if 'build' in by and by['build'].get('character')!=scope.get('character'):
            problems.append('Build belongs to another character')
        if 'delivery' in by and 'build' in by:
            build_ref=next(r for r in rows if r['id']=='build')['evidence'][0]
            if by['delivery']['build_sha256']!=build_ref['sha256']:
                problems.append('Delivery proof belongs to another build')
    except (OSError,ValueError,KeyError,TypeError) as exc:problems.append('Checkpoint identity mismatch: '+str(exc))
    return problems


def _processed_ids(build):
    plan=build['plan']
    result={r['source_uuid'] for key in ('reduce_entries','region_entries') for r in plan.get(key,[])}
    result.update(uid for group in plan.get('merge_groups',[]) for uid in group['sources'])
    result.update(r['uuid'] for r in plan.get('discard',[]))
    outputs={r['result_uuid'] for r in build['outputs']}
    # A valid in-place replacement can retain its identity; stale backups cannot.
    return sorted(result-outputs)


def _open_receipt(root,scene):
    """Require a real successful registered reopen newer than the saved file."""
    repository=Path(__file__).resolve().parents[6]
    states=[]
    for path in (Path(root)/'.info/operations').glob('*/state.json'):
        state=read(path)
        if state.get('api_id')=='maya.asset.maya_open_scene' and state.get('status')=='SUCCESS':states.append(state)
    for state in sorted(states,key=lambda x:x['updated_at'],reverse=True):
        if state['updated_at']<Path(scene).stat().st_mtime:continue
        task=state['task_id']
        candidates=list((repository/'audit').glob('*/'+task+'.json'))
        for path in candidates:
            for line in reversed(path.read_text(encoding='utf-8').splitlines()):
                event=json.loads(line)
                if event.get('status')!='SUCCESS':continue
                data=event.get('detail',{})
                if isinstance(data,str):data=json.loads(data)
                receipt=data.get('detail',data.get('receipt',data))
                actual=receipt.get('output',{}).get('scene')
                if actual and Path(actual).resolve()==Path(scene).resolve():
                    return {'task_id':task,'path':str(path),'sha256':sha(path),'completed_at':state['updated_at']}
    # A composed repair invokes the same native open owner inside one registered
    # CGI call; retain that actual child receipt rather than inventing a task id.
    for path in sorted((Path(root)/'.info/proxy_rig').glob('delivery_reopen_*.json'),key=lambda p:p.stat().st_mtime,reverse=True):
        event=read(path);receipt=event.get('receipt',{})
        actual=receipt.get('output',{}).get('scene')
        if (event.get('producer')=='proxy_rig.delivery_resume.native_reopen' and receipt.get('status')=='SUCCESS'
                and actual and Path(actual).resolve()==Path(scene).resolve()
                and event.get('completed_at',0)>=Path(scene).stat().st_mtime):
            return {'task_id':None,'path':str(path),'sha256':sha(path),'completed_at':event['completed_at'],'kind':'native_child_receipt'}
    return None


def collect(build_path,proof_path,*,run_dir,steps_path,visibility_requirements=()):
    """Read Maya after reopen. Does not change, save or close the current scene."""
    import maya.cmds as cmds
    from .safety import managed
    build_path=managed(build_path,suffix={'.json'});build=read(build_path)
    scene=cmds.file(q=True,sceneName=True)
    if Path(scene).resolve()!=Path(build['output_path']).resolve():raise ValueError('Open scene does not match build')
    proof_path=managed(proof_path,suffix={'.json'})
    if 'source_inventory' in build:
        from .verify_delivery import verify
        source=build['source_inventory']
        inventory_path=managed(source['path'],suffix={'.json'})
        if sha(inventory_path)!=source['sha256']:
            raise ValueError('Build source inventory changed')
        suffix='.gate.json'
        if not proof_path.name.endswith(suffix):
            raise ValueError('Delivery proof path must end in .gate.json')
        native_validation=proof_path.with_name(proof_path.name[:-len(suffix)]+'.json')
        if native_validation.resolve() in {build_path.resolve(), inventory_path.resolve(), Path(steps_path).resolve()}:
            raise ValueError('Delivery validation would overwrite existing evidence')
        validation=verify(str(build_path),str(inventory_path),str(native_validation))
    else:
        from .recovery_verify import verify
        native_validation=proof_path.with_suffix('.validation.json')
        validation=verify(str(build_path),str(native_validation))
    present=cmds.ls(_processed_ids(build),long=True) or [] if _processed_ids(build) else []
    groups=cmds.ls('cgi_proxy_originals*','cgi_proxy_binding_inputs*',type='transform',long=True) or []
    visibility=[]
    declared={(r['node_uuid'],r['attribute']):r['expected'] for r in visibility_requirements}
    for node in cmds.listRelatives(build.get('rig_root','|Group|rig'),allDescendents=True,type='transform',fullPath=True) or []:
        for attr in cmds.listAttr(node,userDefined=True) or []:
            if 'proxy' not in attr.lower() or cmds.getAttr(node+'.'+attr,type=True)!='bool':continue
            key=attr.lower().replace('_','')
            known=key in ('proxymeshvis','proxymeshvisibility')
            uid=(cmds.ls(node,uuid=True) or [''])[0]
            expected=declared.get((uid,attr),False if known else None)
            if expected is not None and type(expected) is not bool:raise ValueError('Expected proxy visibility must be boolean')
            visibility.append({'node_uuid':uid,'plug':node+'.'+attr,'value':bool(cmds.getAttr(node+'.'+attr)),
                               'expected':expected,'classified':expected is not None})
    reopen=_open_receipt(run_dir,scene)
    checks={'native_validation':bool(validation['passed']),'scene_clean':not cmds.file(q=True,modified=True),
            'registered_reopen':reopen is not None,'old_sources_removed':not present,
            'temporary_groups_removed':not groups,'no_retained_old_inputs':not build.get('binding_inputs'),
            'proxy_controls_classified':all(r['classified'] for r in visibility),
            'proxy_controls_saved_off':all(r['expected'] is not None and r['value']==r['expected'] for r in visibility)}
    data={'schema_version':1,'producer':'proxy_rig.delivery_gate.collect','collected_at':time.time(),
          'scene':scene,'scene_sha256':sha(scene),'build_path':str(build_path),'build_sha256':sha(build_path),
          'validation_path':str(native_validation),'validation_sha256':sha(native_validation),
          'steps_path':str(steps_path),'checks':checks,'remaining_sources':present,'remaining_groups':groups,
          'native_scene_modified':bool(cmds.file(q=True,modified=True)),
          'visibility_controls':visibility,'reopen':reopen,'passed':all(checks.values())}
    write(proof_path,data)
    return data


def assess(build_path,proof_path):
    """Offline report gate: exact saved file, native facts, reopen, all checkpoints."""
    result={'passed':False,'violations':[],'missing':[],'proof_path':str(proof_path)}
    if not Path(proof_path).is_file():
        result['missing'].append('缺少保存复开后的独立交付检查')
        from .delivery_resume import continuation
        result['continuation']=continuation(result,build_path,proof_path)
        return result
    try:
        data=read(proof_path);build=read(build_path)
        if data.get('producer')!='proxy_rig.delivery_gate.collect':raise ValueError('Unknown delivery evidence producer')
        if set(data.get('checks',{}))!=CHECKS:raise ValueError('Incomplete native delivery checks')
        if build.get('binding_inputs'):result['violations'].append('Build retains old binding inputs')
        if data.get('remaining_sources') or data.get('remaining_groups'):result['violations'].append('Native inspection found old sources or backup groups')
        if data.get('native_scene_modified') is not False:result['violations'].append('Final scene was not clean during inspection')
        if any(r.get('expected') is None or r.get('value')!=r.get('expected') for r in data.get('visibility_controls',[])):
            result['violations'].append('Saved proxy visibility does not match the verified requirement')
        bindings=[(data['scene'],data['scene_sha256']),(build_path,data['build_sha256']),
                  (data['validation_path'],data['validation_sha256'])]
        if Path(data['scene']).resolve()!=Path(build['output_path']).resolve():raise ValueError('Evidence belongs to another scene')
        for path,expected in bindings:
            if sha(path)!=expected:raise ValueError('Delivery evidence is stale: '+str(path))
        reopen=data.get('reopen')
        if not reopen:result['violations'].append('Missing registered reopen receipt')
        if reopen and sha(reopen['path'])!=reopen['sha256']:raise ValueError('Reopen receipt changed')
        result['violations'] += [key for key,value in data['checks'].items() if value is not True]
        steps=Path(data['steps_path'])
        if not steps.is_file():result['missing'].append('缺少八阶段执行核对记录')
        else:result['missing'] += check_steps(read(steps))
        result['checks']=data['checks']
    except (OSError,ValueError,KeyError,TypeError) as exc:result['violations'].append(str(exc))
    result['passed']=not result['violations'] and not result['missing']
    from .delivery_resume import continuation
    result['continuation']=continuation(result,build_path,proof_path)
    return result
