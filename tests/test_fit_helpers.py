import numpy as np
import pytest
from cgi_pipeline.capabilities.maya.fit_metrics import frame_axes,resample_curve,pole_reference,group_trajectories
from cgi_pipeline.capabilities.maya.fit_axes import desired_frames,orient
from cgi_pipeline.capabilities.maya.fit_native import sample_poses

def node(point,parent=None):
    m=np.eye(4);m[3,:3]=point
    return {'position':list(point),'matrix':m.ravel().tolist(),'path':'|FitSkeleton|'+('p|' if parent else '')+'n','parent':parent,'attrs':{}}

def test_equal_arc_length_does_not_evenly_divide_world_height():
    out=resample_curve([[0,0,0],[0,0,2],[0,6,2]],5)
    np.testing.assert_allclose(out,[[0,0,0],[0,0,2],[0,2,2],[0,4,2],[0,6,2]])
    with pytest.raises(ValueError):resample_curve([[0,0,0],[0,0,0]],3)

def test_pole_target_is_compared_in_RP_plane():
    r=pole_reference([0,0,0],[0,1,1],[0,2,0],[0,100,20])
    assert r['plane_alignment']==pytest.approx(1)
    assert pole_reference([0,0,0],[0,1,0],[0,2,0])['direction'] is None

def test_virtual_wrist_and_native_world_axes_are_not_child_aims():
    s={'p':node([0,0,0]),'n':node([1,0,0],'p')};s['p']['attrs']['worldOrient']=3
    with pytest.raises(ValueError,match='world axis'):desired_frames(s,{'p':[0,0,0]},{'p':{'mode':'aim','target':'n','outward':[0,1,0]}})
    frames=desired_frames(s,{'p':[0,0,0],'n':[1,0,0]},{'p':{'mode':'native_world'},'n':{'mode':'virtual','target':[1,0,3],'outward':[0,1,0]}})
    np.testing.assert_allclose(np.array(frames['n']).reshape(4,4)[0,:3],[0,0,1])
    np.testing.assert_allclose(frames['p'],s['p']['matrix'])
    with pytest.raises(ValueError,match='Explicit axis'):orient({'n':[1,0,0]},{'n':None},{'n':[0,1,0]})

def test_roll_error_creates_group_convergence_while_lengths_stay_correct():
    s={'a0':node([-1,0,0]),'a1':node([-1,0,3],'a0'),'b0':node([1,0,0]),'b1':node([1,0,3],'b0')}
    for n,sign in [('a0',-1),('b0',1)]:
        axes=frame_axes([0,0,1],[sign*.2,1,0]);m=np.array(s[n]['matrix']).reshape(4,4);m[:3,:3]=axes;s[n]['matrix']=m.ravel().tolist()
    chains={'a':['a0','a1'],'b':['b0','b1']};poses={'flex':{n:[(0,2,-90)] for n in chains}}
    facts=group_trajectories(s,chains,poses,[0,0,0],np.eye(3))['flex']
    assert facts['transverse_tip_gaps'][0]<2
    assert all(r['length_retention_error']<1e-12 for r in facts['chains'].values())
    assert 'passed' not in facts

class Commands:
    def __init__(self):self.values={'root.rz':7,'ip.rz':3};self.selection=['old'];self.frame=12
    def objExists(self,p):return p in self.values
    def getAttr(self,p,**kw):return True if kw.get('settable') else self.values[p]
    def setAttr(self,p,v):self.values[p]=v
    def currentTime(self,t=None,**kw):
        if kw.get('q'):return self.frame
        self.frame=t
    def ls(self,**kw):return self.selection[:]
    def select(self,items=None,**kw):self.selection=[] if kw.get('clear') else list(items)
    def refresh(self,**kw):pass

def test_each_pose_starts_from_original_and_returns_original_afterwards():
    c=Commands();seen=[]
    result=sample_poses({'one':{'root.rz':30},'two':{'ip.rz':20}},lambda:seen.append(c.values.copy()),c)
    assert seen==[{'root.rz':30,'ip.rz':3},{'root.rz':7,'ip.rz':20}]
    assert c.values=={'root.rz':7,'ip.rz':3} and result['restored']

def test_readback_exception_still_restores_controls_frame_and_selection():
    c=Commands()
    def fails():c.selection=[];c.frame=99;raise RuntimeError('observation failed')
    with pytest.raises(RuntimeError,match='observation failed'):sample_poses({'one':{'root.rz':30}},fails,c)
    assert c.values=={'root.rz':7,'ip.rz':3} and c.frame==12 and c.selection==['old']
