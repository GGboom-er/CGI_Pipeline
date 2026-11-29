"""Native ADV start queries own solver identity, not descendant lookups."""
import sys
from types import ModuleType
from cgi_pipeline.capabilities.maya import fit_run

def test_keeps_actual_leg_arm_and_finger_roots_not_descendant_variants(monkeypatch):
    maya=ModuleType('maya');mel=ModuleType('maya.mel');maya.mel=mel
    roots={'Hip':['Leg','Hip','Knee','Ankle','ikRPsolver','2'],
           'Shoulder':['Arm','Shoulder','Elbow','Wrist','ikRPsolver','2'],
           'IndexFinger1':['ArmIndex','IndexFinger1','IndexFinger2','IndexFinger3','ikRPsolver','2'],
           'ThumbFinger1':['ArmThumb','ThumbFinger1','ThumbFinger2','ThumbFinger3','ikRPsolver','2']}
    lookup={**roots,'Knee':roots['Hip'],'Ankle':roots['Hip'],
            'Toes':['Leg','Hip','Knee','Toes','ikRPsolver','2'],
            'ToesEnd':['Leg','Hip','Ankle','ToesEnd','ikRPsolver','2'],
            'IndexFinger2':roots['IndexFinger1'],'ThumbFinger3':roots['ThumbFinger1'],
            'Root':['Spine','Root','Spine2','Chest','ikSplineSolver','6']}
    calls=[]
    def evaluate(code):
        name=code.split('"')[1];calls.append(name);return lookup[name]
    mel.eval=evaluate
    monkeypatch.setitem(sys.modules,'maya',maya)
    monkeypatch.setitem(sys.modules,'maya.mel',mel)
    assert fit_run.native_ik_contracts(dict.fromkeys(lookup))==roots
    assert calls==list(lookup)  # Inventory still queries every actual node.
