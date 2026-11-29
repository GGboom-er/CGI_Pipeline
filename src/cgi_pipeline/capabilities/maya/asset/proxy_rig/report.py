"""One self-contained, image-backed HTML delivery from verified build evidence."""
from __future__ import annotations

import base64
import html
import json
import re
from datetime import datetime
import time
from pathlib import Path


def capture_delivery_views(specifications, run_dir, output_path, panel="modelPanel5", reference_views=None, default_material=False):
    """Workflow supplies semantic targets and optional image_size per view.

    The common framing and native capture share that size; no image stretching.
    """
    for spec in specifications:
        if 'angle' in spec:
            raise ValueError('Use rotation=[x,y,z], not angle; an ignored angle would repeat the front view')
    import maya.cmds as cmds
    from cgi_pipeline.capabilities.maya.scene_view import inspection_display
    from cgi_pipeline.capabilities.maya.scene_inspection_style import inspection_style
    from cgi_pipeline.capabilities.maya.asset.maya_capture_viewport.maya_capture_viewport import execute
    from .safety import managed
    references = {r["label"]: r for r in (reference_views or [])}
    results = []
    try:
        with inspection_style(cmds, panel, default_material=default_material,match_current=True):
            for spec in specifications:
                started = time.perf_counter()
                cmds.modelEditor(panel,e=True,useDefaultMaterial=spec.get('default_material',default_material),
                                 wireframeOnShaded=spec.get('wireframe',True))
                previous = references.get(spec['label'], {})
                reference = dict(previous['camera_state']) if previous.get('camera_state') else None
                if reference and 'aspect' not in reference:
                    pixels = previous.get('observation', {})
                    if pixels.get('width') and pixels.get('height'):
                        reference['aspect'] = pixels['width']/pixels['height']
                with inspection_display(cmds, panel, spec["targets"], rotation=spec.get("rotation", [0, 0, 0]),
                                        camera_state=reference, visibility_overrides=spec.get("visibility_overrides"),
                                        attribute_overrides=spec.get("attribute_overrides"), near_clip=spec.get('near_clip',1.),
                                        reuse_display=True,image_size=spec.get('image_size')) as camera:
                    receipt = execute({"run_dir": run_dir, "parameters": {"scope": "viewport", "panel": panel,
                                       'image_size':spec.get('image_size',[])}})
                    if receipt["status"] != "SUCCESS":
                        raise RuntimeError(receipt.get("error", "Capture failed"))
                    results.append({"label": spec["label"], **receipt["output"], "camera_state": camera,
                                    "display_state": spec.get("attribute_overrides", {}), 'default_material':spec.get('default_material',default_material),
                                    "seconds": time.perf_counter() - started})
    finally:
        managed(output_path).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    return results


def output_sources(plan):
    result={g['output_name']:list(g['sources']) for g in plan['merge_groups']}
    result.update({r['output_name']:[r['source_uuid']] for r in plan['reduce_entries']})
    for entry in plan.get('region_entries',[]):
        for region in entry['regions']:
            owners=result.setdefault(region['output_name'],[])
            if entry['source_uuid'] not in owners:owners.append(entry['source_uuid'])
    return result


def part_summaries(build):
    plan = build['plan']
    before = {r['source_uuid']: r['before']['counts']['faces'] for r in build.get('geometry_rows', [])}
    for row in build.get('regional_outputs',[]):
        before.update(row.get('source_before_faces',{row['source_uuid']:row['before_faces']}))
    mapping=output_sources(plan)
    result = []
    for part in plan.get('review_parts', []):
        ids = set(part['sources'])
        faces = part['before_faces'] - sum(before[u] for u in ids & set(before))
        for output in build['outputs']:
            owners = set(mapping[output['result'].rsplit('|', 1)[-1]])
            if owners & ids:
                if not owners <= ids:
                    raise ValueError('Output crosses semantic parts')
                faces += output['faces']
        merged_ids={u for g in plan['merge_groups'] if set(g['sources']) <= ids for u in g['sources']}
        for output in build.get('regional_outputs',[]):
            owners=set(output.get('source_uuids',[output['source_uuid']]))
            if len(owners)>1 and owners<=ids:merged_ids.update(owners)
        merged=len(merged_ids)
        result.append({**part, 'after_faces': faces, 'merged_models': merged,
                       'reduction_percent': 100*(1-faces/part['before_faces']) if part['before_faces'] else 0})
    return result



def _comparison_panels(parts, views, specifications, decisions, render_pair):
    """Group additional captures under their part, keeping unmatched views accessible."""
    from .delivery_review import PART_DECISIONS

    esc = html.escape
    by_part = {p['id']: [] for p in parts}
    specs = {v['label']: v for v in specifications}
    reviewed = {d['part']: d for d in decisions}
    extra = []
    for key in views:
        if key in ('front', 'side', 'back') or key in by_part:
            continue
        spec = specs.get(key, {})
        owner = spec.get('part_id')
        if owner not in by_part:
            sources = set(spec.get('sources', []))
            matches = [p['id'] for p in parts if sources and sources <= set(p['sources'])]
            if len(matches) != 1:
                matches = [p for p in by_part if key.casefold().startswith(p.casefold())]
            owner = matches[0] if len(matches) == 1 else None
        (by_part[owner] if owner in by_part else extra).append(key)

    groups = [(p['label'], [p['id'], *by_part[p['id']]], p) for p in parts]
    if extra:
        groups.append(('其他视图', extra, None))
    if not groups:
        return ''

    def tabs(items, css, label):
        buttons = []
        for i, (target, caption) in enumerate(items):
            selected = 'true' if i == 0 else 'false'
            buttons.append(f'<button role="tab" id="tab-{target}" aria-controls="{target}" '
                           f'aria-selected="{selected}" tabindex="{0 if i == 0 else -1}">{esc(caption)}</button>')
        return f'<div class="{css}" role="tablist" aria-label="{esc(label)}">' + ''.join(buttons) + '</div>'

    nav = [(f'part-{i}', name) for i, (name, _, _) in enumerate(groups)]
    panels = []
    for i, (label, keys, part) in enumerate(groups):
        target = nav[i][0]
        heading = f'<strong>{esc(label)}</strong>'
        observation = ''
        if part:
            old, new = part['before_faces'], part['after_faces']
            change = '几何保留，未减面' if old == new else f"减少 {part['reduction_percent']:.1f}%"
            heading += f'<span>{old:,} → {new:,} 面 · {change}</span>'
            if part['merged_models']:
                heading += f"<span>{part['merged_models']} 个模型参与合并</span>"
            decision = reviewed.get(part['id'])
            if decision:
                heading += '<b>' + esc(PART_DECISIONS[decision['decision']]) + '</b>'
                observation = '<p class="observation">' + esc(decision['observation']) + '</p>'
        captures = []
        subnav = []
        for j, key in enumerate(keys):
            spec = specs.get(key, {})
            title = spec.get('title') or (label if part and key == part['id'] else key)
            slot = f'subpanel-{i}-{j}'
            subnav.append((slot, title))
            hidden = ' hidden' if j else ''
            captures.append(f'<div class="view-panel" id="{slot}"{hidden}>{render_pair(key)}</div>')
        hidden = ' hidden' if i else ''
        panels.append(f'<div class="part-panel" role="tabpanel" id="{target}" aria-labelledby="tab-{target}"{hidden}>'
                      f'<div class="part-heading">{heading}</div>{observation}'
                      + (tabs(subnav, 'view-tabs', label) if len(subnav) > 1 else '') + ''.join(captures) + '</div>')
    return ('<section class="parts"><h2>部位对比 <small>左原件 / 右优化后 · 点击放大</small></h2>'
            + tabs(nav, 'part-tabs', '部位') + ''.join(panels) + '</section>')


def write_delivery(build_path, before_views_path, after_views_path, validation_path, output_path, execution_path=None, review_path=None):
    from .safety import managed
    from . import delivery_review
    load = lambda p: json.loads(managed(p, suffix={'.json'}).read_text(encoding='utf-8'))
    build, before, after, validation = map(load, (build_path, before_views_path, after_views_path, validation_path))
    if not managed(build['output_path'],suffix={'.ma','.mb'}).is_file():
        raise ValueError('Saved Proxy file is missing')
    execution = load(execution_path) if execution_path else {}
    esc = lambda x: html.escape(str(x))
    duration = lambda x: '未单独计时' if x is None else f'{x:.2f} 秒'
    parts = part_summaries(build)
    if parts and sum(p['after_faces'] for p in parts) != build['after']['faces']:
        raise ValueError('Part totals differ from saved candidate')
    prior, current = ({v['label']: v for v in vs} for vs in (before, after))
    if len(prior) != len(before) or len(current) != len(after) or set(prior) != set(current):
        raise ValueError('Before/after view labels must be unique and paired')
    if validation.get('scene') and Path(validation['scene']).resolve() != Path(build['output_path']).resolve():
        raise ValueError('Validation belongs to a different saved candidate')
    planned_views = [v['label'] for v in build['plan'].get('review_views', [])]
    review_input = review_path or execution.get('review_path')
    searches = list(build['plan'].get('geometry_search', {}).values())
    searches += [r['search'] for e in build['plan'].get('region_entries', []) for r in e['regions'] if r.get('search')]
    review = delivery_review.normalize(
        load(review_input) if review_input else execution.get('review'), set(current),
        [p['id'] for p in parts], validation['passed'], planned_views,
        expression_required=any(o.get('blendshape',{}).get('node') for o in build.get('regional_outputs',[])),
        visual_decisions_required=any(s.get('mode')=='visual' for s in searches))
    from .delivery_gate import assess
    gate=assess(build_path,Path(validation_path).with_suffix('.gate.json'))
    if not gate['passed'] and review['decision']=='ready_for_user':
        review['decision']='needs_revision' if gate['violations'] else 'pending_review'
    continuation=dict(gate['continuation'])
    if gate['passed'] and review['decision']!='ready_for_user':
        continuation.update(status='CONTINUE',action='revise_or_complete_visual_review',publish=False,
                            resume_stage='review',parts=[d['part'] for d in review['part_decisions'] if d['decision']!='accept'])
    def image(view):
        encoded = base64.b64encode(managed(view['output_path'], suffix={'.png'}).read_bytes()).decode('ascii')
        return '<img alt="'+esc(view['label'])+'" src="data:image/png;base64,'+encoded+'">'
    view_specs = {v['label']:v for v in build['plan'].get('review_views', [])}
    geometry_rows = {r['source_uuid']:r for r in build.get('geometry_rows', [])}
    def pair(key):
        if key not in prior or key not in current:
            raise ValueError('Missing before/after image: '+key)
        metric = ''
        spec = view_specs.get(key, {})
        sources = set(spec.get('sources') or [])
        rows = [geometry_rows[u] for u in sources if u in geometry_rows]
        if sources and len(rows) == len(sources) and all('after' in r for r in rows):
            old = sum(r['before']['counts']['faces'] for r in rows)
            new = sum(r['after']['counts']['faces'] for r in rows)
            metric = f'<p>{old:,} → {new:,} 面</p>'
        return (metric + f'<div class="compare" id="view-{esc(key)}" data-mode="split"><div class="pair">'
                f'<figure>{image(prior[key])}<figcaption>原件</figcaption></figure>'
                f'<figure>{image(current[key])}<figcaption>优化后</figcaption></figure></div>'
                f'<button class="enlarge" aria-label="放大 {esc(key)} 前后对比">放大对比 ↗</button></div>')
    t = build['timing_seconds']
    weight_time = build.get('source_processing_times', {}).get('source_weights', 0.)
    assembly_time = sum(build.get('source_processing_times', {}).get(k,0.) for k in ('join','bind'))
    regional_weight = build.get('regional_weight_seconds', 0.)
    before_capture_time=(0. if execution.get('reused_before_views') else
                         execution.get('source_capture_batch_seconds',sum(v.get('seconds',0.) for v in before)))
    scored = [s for s in searches if s.get('mode')!='visual']
    bands = sorted({tuple(s['score_band']) for s in scored})
    search_input = 'Maya Reduce'
    if scored:
        search_input += '；目标 '+ ' / '.join(f'{a:g}–{b:g}' for a,b in bands)
        search_input += '；每组最多 '+str(max(s.get('max_evaluations',5) for s in scored))+' 次'
    if any(s.get('mode')=='visual' for s in searches):search_input += '；视觉决策，每施工组一次'
    decision_label = delivery_review.DECISIONS[review['decision']]
    neighbor_rings = build['plan'].get('weights',{}).get('neighbor_rings',build['weights'].get('neighbor_rings'))
    neighbor_text = str(neighbor_rings)+' 圈' if neighbor_rings is not None else '未记录'
    steps = [
      ('1 获取资产与进入沙盒', '角色 '+build['character'], '正式绑定：'+build['source_master']['path']+'\n沙盒输入：'+build['source_scene'], (execution['sandbox_open_seconds']+execution.get('checkpoint_seconds',0.)) if execution.get('sandbox_open_seconds') is not None else None),
      ('2 预清理、分析与观察', '当前角色结构与视图', f"{len(parts)} 个部位", execution.get('preparation_seconds',0.)+execution.get('source_inspection_seconds',0.)+execution.get('source_filter_seconds',0.)+execution.get('source_capture_retake_seconds',0.)+sum(t.get(k,0.) for k in ('inventory_initial','preflight','plan_validation'))+before_capture_time),
      ('3 分件权重剪枝', f"最大影响 {build['weights']['max_influences']}；阈值 {build['weights']['threshold']}；邻域 {neighbor_text}", '权重处理完成', weight_time+regional_weight),
      ('4 分区域减面与继承', search_input, f"{build['before']['faces']:,} → {build['after']['faces']:,} 面", max(0., t.get('reduce',0.)-weight_time-assembly_time)+max(0.,t.get('regional',0.)-regional_weight)),
      ('5 合并与替换', '按绑定与显隐分组', f"{sum(p['merged_models'] for p in parts):,} 个模型参与合并", assembly_time+sum(t.get(k,0.) for k in ('combine','outputs','replace'))),
      ('6 清理、检查与保存', '最终输出', '保存完成', sum(t.get(k,0.) for k in ('weights','discard','material_cleanup','inventory_final','retained_validation','save'))),
      ('8 复开与审查', f"{len(after)} 个结果视图", decision_label, execution.get('reopen_seconds',0.)+execution.get('verification_seconds',0.)+execution.get('verification_retry_seconds',0.)+execution.get('delivery_capture_retake_seconds',0.)+execution.get('delivery_capture_batch_seconds',sum(v.get('seconds',0.) for v in after))+execution.get('final_reopen_seconds',0.)+execution.get('final_verification_seconds',0.)+execution.get('final_capture_seconds',0.))]
    if build.get('finalization'):
        f = build['finalization']
        controls = build.get('controller_setup') or {}
        steps.insert(-1,('7 最终清理与控制器准备', '候选文件',
                      f"删除 {f['deleted_sources']:,} 个施工原件；控制器 Tag {controls.get('tagged_count', 0):,} 个",
                      f['total_seconds']))
    # Use the recorded verification time so regenerating a report does not extend production time.
    proof_path = Path(validation_path).with_suffix('.gate.json')
    proof = load(proof_path) if gate['passed'] else {}
    started_at = execution.get('task_started_at')
    ended_at = proof.get('collected_at')
    if started_at and ended_at:
        try:
            start = datetime.fromisoformat(started_at)
            if start.tzinfo is not None and ended_at >= start.timestamp():
                steps.append(('制作至复开验证', '含判断和等待', '截至本次交付验证取证', ended_at-start.timestamp()))
        except (TypeError, ValueError, OverflowError):
            pass
    timing = ''.join('<tr>'+''.join('<td>'+esc(v)+'</td>' for v in (n,i,o,duration(sec)))+'</tr>' for n,i,o,sec in steps)
    cards = _comparison_panels(parts, current, build['plan'].get('review_views', []), review['part_decisions'], pair)
    three = ''.join('<article><h3>'+name+'</h3>'+pair(key)+'</article>'
                    for key,name in [('front','正面'),('side','侧面'),('back','背面')])
    region_names={'head_expression':'头部与颈部过渡','hands':'手部保护区','body_surface':'可优化身体','cloth_surface':'连体服装主体'}
    region_rows=''.join('<tr>'+''.join('<td>'+esc(v)+'</td>' for v in
        (region_names.get(r['region'],r['region']),f"{r['before_faces']:,}",f"{r['after_faces']:,}",f"{100*(1-r['after_faces']/r['before_faces']):.1f}%"))+'</tr>'
        for out in build.get('regional_outputs',[]) for r in out['regions'])
    regional_table=('<details><summary>区域细分</summary><table><tr><th>区域</th><th>优化前面数</th><th>优化后面数</th><th>减少比例</th></tr>'+region_rows+'</table></details>') if region_rows else ''
    part_labels = {p['id']:p['label'] for p in parts} | {'overall':'整体'}
    check_labels = delivery_review.CHECKS | {'structure':'结构'}
    badges = ''.join('<span class="review-check" data-status="'+v['status']+'">'+esc(check_labels[k])+'：'+delivery_review.STATUS_LABELS[v['status']]+'</span>' for k,v in review['checks'].items())
    issue_rows = ''.join('<tr>'+''.join('<td>'+esc(v)+'</td>' for v in (
        ' / '.join(part_labels[p] for p in issue['parts']),issue['problem'],issue['cause'],issue['action']))+'</tr>'
        for issue in review['issues'] if issue['state']=='open')
    visual_notes = '<section class="review" data-decision="'+review['decision']+'"><h2>审查结论 <span>'+decision_label+'</span></h2><p>'+str(len(review['reviewed_views']))+' 组视图已审查。</p><div class="review-checks">'+badges+'</div>'
    if issue_rows:
        visual_notes += '<table id="review-issues"><tr><th>部位</th><th>问题</th><th>原因</th><th>处理</th></tr>'+issue_rows+'</table>'
    if review['missing_views'] or review['unreviewed_views']:
        visual_notes += '<details><summary>审查缺口</summary><p>'+esc('缺少视图：'+', '.join(review['missing_views']) if review['missing_views'] else '')+'</p><p>'+esc('尚未审查：'+', '.join(review['unreviewed_views']) if review['unreviewed_views'] else '')+'</p></details>'
    visual_notes += '<p>交付检查'+('通过' if gate['passed'] else '未放行')+'。</p>'
    for blocker in gate['violations']+gate['missing']:
        visual_notes += '<p>'+esc(blocker)+'</p>'
    visual_notes += '</section>'
    revision=build.get('delivery_revision')
    if revision:
        visual_notes += '<section class="review"><h2>交付修正</h2><p>'+esc(
            '已将 '+str(revision.get('scalar_consumers_rewired',0))+' 条组合表情读数迁入代理，删除 '+str(len(revision.get('deleted_sources',[])))+' 个原来保留的旧输入；cgi_proxy_binding_inputs 已清空删除。')+'</p>'
        if revision.get('wrap'):
            visual_notes += '<p>原生 wrap 已由保留完整对应的代理头部驱动，静态基准按同一映射裁成头部范围；旧身体、旧衣服和旧全身 wrap 基准已删除。Proxy Mesh Vis 已保存为 off。</p>'
        sample=revision.get('sample_validation',{})
        visual_notes += '<p>'+esc('头部转动与组合表情有界抽查：'+('通过' if sample.get('passed') else '待检查')+'；迁移前后最大坐标差 '+str(sample.get('maximum_difference','未记录'))+'。完整动画与全部表情姿态未验收。本次修正总耗时未单独完整计时，原制作计时不含修正。')+'</p>'
        for view in revision.get('final_views',[]):
            visual_notes += '<figure>'+image(view)+'<figcaption>'+esc(view['label'])+' · Proxy Mesh Vis off 的真实交付状态</figcaption></figure>'
        if revision.get('final_views'):
            visual_notes += '<p>下面沿用原减面前后几何对比；其整体图保持原显隐比较条件，交付显隐以上图为准。各翼组局部图按明确的对应状态比较。</p>'
        visual_notes += '</section>'
    ratio = 100*(1-build['after']['faces']/build['before']['faces'])
    version = re.search(r'_proxyRig_(v\d+)(?:\D|$)', Path(build['output_path']).stem, re.I)
    title = esc(build['character']) + ' · Proxy Rig' + (' · ' + version.group(1) if version else '')
    cache = build.get('geometry_cache') or {}
    cache_note = '本次构建未记录几何缓存统计。'
    if isinstance(cache, dict):
        fields = [('count', '条目'), ('hits', '命中'), ('misses', '未命中')]
        figures = [f'{label} {cache[key]}' for key, label in fields if isinstance(cache.get(key), int)]
        if figures:
            cache_note = ' · '.join(figures)
    text = Path(__file__).with_name('delivery.html').read_text(encoding='utf-8')
    values = {
        'TITLE': title, 'TOTAL': f"{build['before']['faces']:,} → {build['after']['faces']:,} 面 <span>整体减少 {ratio:.1f}%</span>",
        'FILE_URI': esc(Path(build['output_path']).as_uri()), 'FILE_PATH': esc(build['output_path']),
        'VISUAL_NOTES': visual_notes, 'TIMING': timing, 'REGIONS': regional_table,
        'PARTS': cards, 'THREE_VIEWS': three,
        'CACHE': '<details class="geometry-cache"><summary>减面缓存</summary><p>'+esc(cache_note)+'</p></details>',
        'SOURCE_NOTE': 'Master '+esc(build['source_master']['version'])+' · 模型 '+f"{build['before']['meshes']:,} → {build['after']['meshes']:,}",
        'BUILD_SCOPE': '构建 '+duration(build['timing_totals_seconds']['api_before_report'])}
    text = re.sub(r'%%([A-Z_]+)%%', lambda match: values[match[1]], text)
    target = managed(output_path, suffix={'.html'})
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')
    model = {'schema_version':1,'character':build['character'],'source_master':build['source_master'],
             'artifacts':{key:str(managed(path).resolve()) if path else None for key,path in
                          [('build',build_path),('before',before_views_path),('after',after_views_path),
                           ('validation',validation_path),('review',review_input)]},
             'source_scene':build['source_scene'],'output_path':build['output_path'],
             'before':build['before'],'after':build['after'],'review':review,'delivery_revision':revision,'delivery_gate':gate,'continuation':continuation,
             'steps':[{'name':n,'input':i,'result':o,'seconds':sec} for n,i,o,sec in steps],
             'parts':[{k:v for k,v in p.items() if k!='sources'} for p in parts],
             'views':{'before':before,'after':after}}
    target.with_suffix('.json').write_text(json.dumps(model,ensure_ascii=False,indent=2),encoding='utf8')
    return str(target)


def write_geometry_trial(data, before, after, comparison, output_path):
    """Fill the same fixed viewer template for a bounded geometry experiment."""
    from .safety import managed
    esc = lambda value: html.escape(str(value))
    image = lambda v: '<img alt="前臂羽毛" src="data:image/png;base64,'+base64.b64encode(managed(v['output_path'],suffix={'.png'}).read_bytes()).decode('ascii')+'">'
    buttons = ''.join('<button data-mode-button="'+mode+'" aria-pressed="'+str(mode=='after').lower()+'">'+label+'</button>'
                      for mode,label in [('before','优化前'),('after','优化后'),('split','并排比较')])
    pair = '<div class="compare" data-mode="after"><div class="toolbar">'+buttons+'</div><div class="pair"><figure>'+image(before)+'<figcaption>优化前</figcaption></figure><figure>'+image(after)+'<figcaption>优化后</figcaption></figure></div></div>'
    timing = ''.join('<tr>'+''.join('<td>'+esc(value)+'</td>' for value in (r['step'],r['input'],r['output'],f"{r['seconds']:.3f} 秒"))+'</tr>' for r in data['steps'])
    group_rows = ''.join('<tr>'+''.join('<td>'+esc(value)+'</td>' for value in (str(i+1),len(g['shells']),g['faces'],call['after_faces'],f"{100*(1-call['after_faces']/g['faces']):.1f}%"))+'</tr>' for i,(g,call) in enumerate(zip(data['groups'],data['reduce_calls'])))
    note = '<section class="visual-warning"><h2>试验结论与范围</h2>'+''.join('<p>'+esc(n)+'</p>' for n in data['visual_notes'])+'</section>'
    reduced=100*(1-data['after_faces']/data['before_faces'])
    values = {'TITLE':'pengMoWang · 前臂分组减面试验','TOTAL':f"{data['before_faces']:,} → {data['after_faces']:,} 面 <span>减少 {reduced:.1f}% · 两次 Reduce</span>",
        'FILE_URI':esc(Path(data['output_path']).as_uri()),'FILE_PATH':esc(data['output_path']),
        'SOURCE_NOTE':'来源：v008 中保留的 Master v003 原始前臂模型。原件保留；本文件为局部工艺试验，不是整角色新版交付。',
        'VISUAL_NOTES':note,'TIMING':timing,'BUILD_SCOPE':'本次局部施工 '+f"{data['timings']['construction_total']:.3f}"+' 秒。下表步骤互不重叠；首次载入数值库另列，不把开发及对话时间计入工具执行。',
        'RETRY_NOTE':'没有逐壳创建施工模型；167 个内部壳归为两个面集合。',
        'TIMING_NOTE':esc(data['timing_note']),'SUMMARY':'<tr><td>前臂羽毛局部</td><td>1 个原始合并模型</td><td>'+f"{data['before_faces']:,}"+'</td><td>'+f"{data['after_faces']:,}"+'</td><td>'+f'{reduced:.1f}%'+'</td></tr>',
        'PART_NOTE':'1280 × 768 原生 PNG；前后同相机、同显示条件，点击图片可查看原尺寸。',
        'REGIONS':'<h2>两个施工组</h2><table><tr><th>处理组</th><th>内部壳</th><th>优化前面数</th><th>优化后面数</th><th>减少比例</th></tr>'+group_rows+'</table>',
        'PARTS':'<section><h3>前臂羽毛</h3>'+pair+'</section>',
        'WINGS_SECTION':'','THREE_SECTION':'',
        'DISPLAY_NOTE':'默认灰材质、线框、默认灯光强度 1、双面照明和 Un-tone-mapped (sRGB)。本次只观察一个局部，不重复拍整角色三视图。'}
    text = Path(__file__).with_name('geometry_trial.html').read_text(encoding='utf8')
    for key,value in values.items(): text=text.replace('%%'+key+'%%',value)
    if '%%' in text: raise ValueError('Unfilled trial report field')
    target=managed(output_path,suffix={'.html'});target.write_text(text,encoding='utf8')
    return str(target)
