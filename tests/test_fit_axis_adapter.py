from copy import deepcopy
import sys
import types
import numpy as np
import pytest
from cgi_pipeline.capabilities.maya import fit_run as F,fit_axes as A

def setup(monkeypatch,fail_native=False):
    rows={}
    for name,point,parent,path in [('p',[0,0,0],'FitSkeleton','|FitSkeleton|p'),('e',[2,0,0],'p','|FitSkeleton|p|e')]:
        matrix=np.eye(4);matrix[3,:3]=point
        rows[name]={'position':point,'matrix':matrix.ravel().tolist(),'parent':parent,'path':path,'attrs':{},'rotate':[0,0,0]}
    locks={n+'.r'+a:True for n in rows for a in 'xyz'};events=[]
    cmds=types.ModuleType('maya.cmds')
    cmds.getAttr=lambda p,**kw:locks[p] if kw.get('lock') else None
    cmds.objExists=lambda p:True
    cmds.attributeQuery=lambda *a,**kw:False
    def attr(p,v=None,**kw):
        if 'lock' in kw:locks[p]=kw['lock']
    cmds.setAttr=attr
    cmds.undoInfo=lambda **kw:events.append(kw)
    def xform(n,**kw):
        events.append(('write',n))
        if 'matrix' in kw:rows[n]['matrix']=list(kw['matrix']);rows[n]['position']=list(kw['matrix'][12:15])
        if 't' in kw:rows[n]['position']=list(kw['t']);rows[n]['matrix'][12:15]=list(kw['t'])
    cmds.xform=xform
    def freeze(*a,**kw):assert not any(locks.values()),'parent freeze visits locked descendants'
    cmds.makeIdentity=freeze
    mel=types.ModuleType('maya.mel')
    def evaluate(expr):
        if fail_native:raise RuntimeError('native refresh failed')
    mel.eval=evaluate
    maya=types.ModuleType('maya');maya.cmds=cmds;maya.mel=mel
    for name,module in [('maya',maya),('maya.cmds',cmds),('maya.mel',mel)]:monkeypatch.setitem(sys.modules,name,module)
    monkeypatch.setattr(F,'collect',lambda:deepcopy(rows))
    monkeypatch.setattr(F,'native_ik_contracts',lambda *args:{})
    plan={'version':1,'native_ik':{},'groups':{'a':{'kind':'appendage','purpose':'test chain','sides':['M']}},
          'joints':{'p':{'role':'appendage','group':'a','purpose':'test hinge','axis':{'mode':'aim','reason':'test direction'}},
                    'e':{'role':'end','group':'a','purpose':'test terminal','axis':{'mode':'inherit','reason':'follow parent'}}}}
    contracts={'p':{'mode':'aim','target':'e','outward':[0,0,1]},'e':{'mode':'inherit'}}
    return rows,locks,events,plan,contracts

def test_full_fit_unlock_and_restore_with_terminal_inheritance(monkeypatch):
    rows,locks,events,plan,contracts=setup(monkeypatch)
    result=A.orient({'p':[0,1,0],'e':[2,0,0]},contracts=contracts,review_plan=plan)
    assert all(locks.values()) and events[-1]=={'closeChunk':True}
    np.testing.assert_allclose(result['after']['p']['position'],[0,1,0])
    np.testing.assert_allclose(result['after']['e']['matrix'][:12],result['after']['p']['matrix'][:12])

def test_native_failure_restores_locks_and_closes_chunk(monkeypatch):
    rows,locks,events,plan,contracts=setup(monkeypatch,fail_native=True)
    with pytest.raises(RuntimeError,match='native refresh failed'):
        A.orient({'p':[0,1,0],'e':[2,0,0]},contracts=contracts,review_plan=plan)
    assert all(locks.values()) and events[-1]=={'closeChunk':True}

def test_contract_disagreement_is_rejected_before_scene_write(monkeypatch):
    rows,locks,events,plan,contracts=setup(monkeypatch);plan['joints']['p']['axis']['mode']='explicit'
    with pytest.raises(ValueError,match='axis_mode_disagrees'):
        A.orient({'p':[0,1,0],'e':[2,0,0]},contracts=contracts,review_plan=plan)
    assert events==[] and all(locks.values())
