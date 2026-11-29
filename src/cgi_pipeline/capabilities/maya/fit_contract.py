"""Review coverage, not anatomical judgement. Pure functions; no Maya mutation."""
from __future__ import annotations

import hashlib
from pathlib import Path

VERSION = 1
ROLES = {'root','spine','chest','neck','head','end','clavicle','shoulder','elbow',
         'wrist','metacarpal','cup','finger','thumb','hip','knee','ankle',
         'forefoot','contact','toe','tail','appendage'}
AXIS_MODES = {'aim','virtual','inherit','native_rp','native_world','native_cup','explicit'}
# Functional names used specially by the pinned native generator, not asset coordinates.
NATIVE_SPECIAL_ROLES = {'Wrist':'wrist','Cup':'cup','Ankle':'ankle','Scapula':'clavicle'}
GROUPS = {'spine','head','arm','hand','finger','thumb','leg','foot','toe','tail','appendage'}
ROLE_GROUP = {'root':'spine','spine':'spine','chest':'spine','neck':'spine','head':'head',
              'clavicle':'arm','shoulder':'arm','elbow':'arm','wrist':'hand','metacarpal':'hand','cup':'hand',
              'finger':'finger','thumb':'thumb','hip':'leg','knee':'leg','ankle':'foot',
              'forefoot':'foot','contact':'foot','toe':'toe','tail':'tail','appendage':'appendage'}
FIT_RULES = {
    'spine': ('topology','spacing','axes','multiaxis'),
    'head': ('topology','axes','pivot_motion'),
    'arm': ('topology','axes','fk_motion'),
    'hand': ('topology','axes','wrist_extension','metacarpal_arc'),
    'finger': ('topology','axes','single_motion','group_spacing'),
    'thumb': ('topology','axes','flexion','opposition'),
    'leg': ('topology','axes','fk_motion'),
    'foot': ('topology','axes','contact_motion'),
    'toe': ('topology','axes','single_motion','group_spacing'),
    'tail': ('topology','axes','chain_motion'),
    'appendage': ('topology','axes','purpose_motion'),
}
NATIVE_RULES = {
    'spine': ('multiaxis',), 'head': ('pivot_motion',),
    'arm': ('fk_motion',),
    'hand': ('wrist_motion',), 'finger': ('group_motion',),
    'thumb': ('opposition',), 'leg': ('fk_motion',),
    'foot': ('roll_rock',), 'toe': ('group_motion',),
    'tail': ('chain_motion',), 'appendage': ('purpose_motion',),
}


def draft(snapshot):
    """An intentionally incomplete inventory: AI must assign actual semantics."""
    return {'version': VERSION, 'joints': {name: {'role': None, 'group': None,
             'purpose': '', 'axis': {'mode': None, 'reason': ''}} for name in snapshot},
            'groups': {}, 'native_ik': {}}


def plan_failures(plan, snapshot, native_ik=None):
    errors = []
    if plan.get('version') != VERSION: errors.append('review_plan_version')
    joints = plan.get('joints', {})
    groups = plan.get('groups', {})
    if set(joints) != set(snapshot): errors.append('review_joint_inventory')
    for name, row in joints.items():
        role = row.get('role'); group = row.get('group'); axis = row.get('axis', {})
        if name in NATIVE_SPECIAL_ROLES and role != NATIVE_SPECIAL_ROLES[name]:
            errors.append(name+':native_special_role')
        if role not in ROLES or group not in groups or not row.get('purpose','').strip():
            errors.append(name+':unassigned_role_group_or_purpose')
        if role in ROLE_GROUP and groups.get(group,{}).get('kind') != ROLE_GROUP[role]:
            errors.append(name+':role_group_mismatch')
        if axis.get('mode') not in AXIS_MODES or not axis.get('reason','').strip():
            errors.append(name+':unassigned_axis_contract')
        attrs = snapshot.get(name, {}).get('attrs', {})
        if any(a in attrs for a in ('worldOrient','worldOrientUp','worldOrientForward')):
            if axis.get('mode') != 'native_world': errors.append(name+':world_axis_contract')
        if role == 'wrist' and axis.get('mode') not in {'virtual','explicit','native_world'}:
            errors.append(name+':wrist_requires_palm_target')
        if role == 'cup' and axis.get('mode') not in {'native_cup','explicit'}:
            errors.append(name+':cup_special_contract')
        if role == 'end' and axis.get('mode') != 'inherit': errors.append(name+':end_inheritance')
    for key, group in groups.items():
        if group.get('kind') not in GROUPS or not group.get('purpose','').strip():
            errors.append(key+':group_kind_or_purpose')
        members = {n for n, j in joints.items() if j.get('group') == key}
        if not members: errors.append(key+':empty_group')
        if not group.get('sides') or len(set(group['sides'])) != len(group['sides']):
            errors.append(key+':explicit_sides_required')
        if group.get('kind') in {'finger','toe'}:
            chains = group.get('chains', [])
            flat = [n for chain in chains for n in chain]
            if not chains or set(flat) != members or len(flat) != len(set(flat)) or any(len(c)<2 for c in chains):
                errors.append(key+':digit_chain_inventory')
            if len(chains) == 1 and not group.get('single_chain_reason','').strip():
                errors.append(key+':single_chain_reason_required')
    if native_ik is not None:
        if plan.get('native_ik') != native_ik: errors.append('native_IK_inventory_or_definition')
        for start, definition in native_ik.items():
            if len(definition) >= 5 and definition[4] == 'ikRPsolver':
                for name in definition[1:3]:
                    if joints.get(name,{}).get('role') in {'hip','knee','shoulder','elbow'}:
                        if joints[name]['axis']['mode'] != 'native_rp': errors.append(name+':RP_axis_contract')
    return sorted(set(errors))


def required(plan, stage):
    """Derive checks from the assigned inventory; no character coordinates."""
    if stage not in {'fit','native'}: raise ValueError('stage must be fit or native')
    result = {}
    base = ('identity','structure','native_refresh','mirror') if stage == 'fit' else (
        'mapping','signed_axes','pose_restore','view_restore','saved_scene','fit_recovery')
    for rule in base: result[stage+'.'+rule] = {'cases': (), 'sides': ()}
    for key, group in plan['groups'].items():
        kind = group['kind']; rules = FIT_RULES[kind] if stage == 'fit' else NATIVE_RULES[kind]
        for rule in rules:
            is_rp=any(plan['joints'].get(start,{}).get('group')==key for start in plan.get('native_ik',{}))
            if rule in {'pole_display','ik_solver','pole_target','ik_motion'} and not is_rp:
                continue
            rid = stage+'.'+key+'.'+rule
            cases = ('root','intermediate','combined') if rule in {'group_spacing','group_motion'} else (
                ('small','mid','large') if rule == 'ik_motion' else (
                ('heel','forefoot','toe_tip','inner','outer') if rule in {'contact_motion','roll_rock'} else ()))
            if rule in {'group_spacing','group_motion'} and not any(len(c)>2 for c in group.get('chains',[])):
                cases=('root',)
            views = ('local_front','local_side') if rule == 'topology' else (
                ('pole_side','pole_top') if rule == 'pole_display' else ())
            result[rid] = {'cases': cases, 'sides': tuple(group['sides']) if stage=='native' else (), 'views': views}
        if stage=='native' and kind in {'arm','leg'} and not is_rp:
            result[stage+'.'+key+'.fk_motion']={'cases':('small','mid','large'),'sides':tuple(group['sides'])}
        if any(j['role']=='cup' and j['group']==key for j in plan['joints'].values()):
            result[stage+'.'+key+'.cup_motion'] = {'cases': ('cup','thumb_little'), 'sides': tuple(group['sides']) if stage=='native' else ()}
    for start,definition in plan.get('native_ik',{}).items():
        if len(definition)<5 or definition[4]!='ikRPsolver':continue
        if stage=='fit':
            result['fit.ik.'+start+'.pole_display']={'cases':(),'sides':(),'views':('pole_side','pole_top')}
        else:
            sides=tuple(plan['groups'][plan['joints'][start]['group']]['sides'])
            result['native.ik.'+start+'.solver_target']={'cases':(),'sides':sides}
            result['native.ik.'+start+'.motion']={'cases':('small','mid','large'),'sides':sides}
    return result


def artifact(path, kind='data', view=''):
    path = Path(path).resolve()
    if kind not in {'data','image','scene'}: raise ValueError('Invalid artifact kind')
    return {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
            'kind': kind, 'view': view}


def artifact_failures(row):
    try:
        path = Path(row['path'])
        if not path.is_absolute() or not path.is_file(): return ['missing_artifact']
        if hashlib.sha256(path.read_bytes()).hexdigest() != row['sha256']: return ['changed_artifact']
        if row.get('kind') not in {'data','image','scene'}: return ['artifact_kind']
    except (KeyError, OSError, TypeError): return ['invalid_artifact']
    return []


def review_failures(plan, review, stage, signature, check_files=True):
    errors = []
    if review.get('scene_signature') != signature: errors.append('stale_'+stage+'_review')
    if review.get('plan') != plan: errors.append('review_plan_changed')
    records = review.get('checks', {}); artifacts = review.get('artifacts', {})
    for rid, spec in required(plan, stage).items():
        row = records.get(rid, {})
        if row.get('status') != 'PASS' or not row.get('observation','').strip() or not row.get('reason','').strip():
            errors.append(rid+':missing_failed_or_unreasoned'); continue
        ids = row.get('evidence', [])
        if not ids or any(e not in artifacts for e in ids): errors.append(rid+':missing_evidence'); continue
        if not set(spec.get('cases',())).issubset(row.get('cases', [])): errors.append(rid+':missing_motion_cases')
        if not set(spec.get('sides',())).issubset(row.get('sides', [])): errors.append(rid+':missing_sides')
        views = {artifacts[e].get('view'): artifacts[e] for e in ids if artifacts[e].get('kind')=='image'}
        expected_views = spec.get('views', ())
        if not set(expected_views).issubset(views): errors.append(rid+':missing_views')
        elif expected_views and len({views[v]['path'] for v in expected_views}) != len(expected_views):
            errors.append(rid+':views_reuse_same_image')
    for eid, row in artifacts.items():
        if check_files: errors.extend(eid+':'+e for e in artifact_failures(row))
    if stage == 'native':
        if review.get('poses_restored') is not True: errors.append('native_pose_not_restored')
        if review.get('views_restored') is not True: errors.append('native_view_not_restored')
        for key in ('saved_scene','fit_recovery'):
            item = artifacts.get(review.get(key), {})
            if item.get('kind') != 'scene': errors.append('native_'+key+'_artifact')
    return sorted(set(errors))


def pending(plan, stage):
    """Create work items only. Never generate a PASS from metrics or filenames."""
    return {rid: {'status':'PENDING','observation':'','reason':'','evidence':[],
                  'cases':[],'sides':[],'required_cases':list(spec.get('cases',())),
                  'required_sides':list(spec.get('sides',())),'required_views':list(spec.get('views',()))}
            for rid, spec in required(plan, stage).items()}
