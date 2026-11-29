from copy import deepcopy

from cgi_pipeline.capabilities.maya.fit_run import CHECKS, release_check,measurement_check
from cgi_pipeline.capabilities.maya.fit_run import fingerprint


def test_mechanical_fit_fingerprint_normalizes_signed_zero_but_rejects_real_edits():
    assert fingerprint({'matrix':[1.,-1e-13]})==fingerprint({'matrix':[1.,1e-13]})
    assert fingerprint({'matrix':[1.,0.]})!=fingerprint({'matrix':[1.,1e-5]})


def accepted():
    return {"stages": ["analysis", "coarse", "refine", "accept"], "fingerprint": "current",
            "joints": {"Wrist": {k: {"passed": True, "evidence": ["actual_report.json"]} for k in CHECKS}}}


def test_complete_current_evidence_releases():
    assert not release_check(accepted(), "current", ["Wrist"])


def test_joint_added_after_review_blocks():
    assert "joint_inventory_mismatch" in release_check(accepted(), "current", ["Wrist", "Finger"])


def test_any_missing_check_blocks():
    for check in CHECKS:
        state = deepcopy(accepted())
        state["joints"]["Wrist"].pop(check)
        assert release_check(state, "current", ["Wrist"])


def test_pose_change_invalidates_review():
    assert "stale_evidence" in release_check(accepted(), "edited", ["Wrist"])


def test_skipped_stage_or_unsupported_pass_value_blocks():
    state = accepted(); state["stages"].remove("coarse")
    assert release_check(state, "current", ["Wrist"])


def test_report_from_before_label_or_geometry_edit_cannot_be_reapproved():
    report={'scene_signature':'before_edit','failures':[],
            'measures':{'Hip':{k:{'passed':True} for k in ['position','axis','structure']}},
            'ik':[{'start':'Hip'}]}
    assert 'stale_measurement_report' in measurement_check(report,'after_drawLabel_edit',['Hip'])
    assert not measurement_check(report,'before_edit',['Hip'])


def test_claimed_success_does_not_override_failed_measurement():
    report={'scene_signature':'current','failures':[],
            'measures':{'Hip':{k:{'passed':True} for k in ['position','axis','structure']}},
            'ik':[{'start':'Hip'}]}
    report['measures']['Hip']['structure']['passed']=False
    assert 'Hip:structure' in measurement_check(report,'current',['Hip'])
    state = accepted(); state["joints"]["Wrist"]["axis"]["passed"] = "yes"
    assert release_check(state, "current", ["Wrist"])
