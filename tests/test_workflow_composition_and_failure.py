from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from cgi_pipeline.core import tasks, workflow_engine


def test_tex_to_rig_profiles_expand_from_one_shared_fragment():
    raw = workflow_engine.load_workflow("tex_to_rig_verify_and_sync")
    sync = workflow_engine.compile_workflow(raw, {"mode": "geometry"})
    full = workflow_engine.compile_workflow(raw, {"mode": "geometry_materials"})
    verify = workflow_engine.compile_workflow(raw, {})

    assert len(sync["steps"]) == 14
    assert [step["step_id"] for step in sync["steps"]] == [
        "resolve_files",
        "export_abc",
        "check_hierarchy_pre",
        "fix_hierarchy_pre",
        "compare_pre",
        "mark_pre",
        "sync",
        "check_hierarchy_post",
        "fix_shapes",
        "verify",
        "mark_post",
        "save",
        "report_pre",
        "report_post",
    ]
    common_full = [
        step for step in full["steps"]
        if step["step_id"] not in {"extract_materials", "assign_materials"}
    ]
    assert common_full == sync["steps"]
    assert [step["step_id"] for step in full["steps"]] == [
        "resolve_files", "export_abc", "extract_materials", "check_hierarchy_pre",
        "fix_hierarchy_pre", "compare_pre", "mark_pre", "sync", "check_hierarchy_post",
        "fix_shapes", "assign_materials", "verify", "mark_post", "save", "report_pre", "report_post",
    ]
    assert [step["step_id"] for step in verify["steps"]] == [
        "resolve_files", "export_abc", "check_hierarchy_pre", "compare_pre", "report_pre",
    ]
    compare = next(step for step in verify['steps'] if step['step_id']=='compare_pre')
    assert verify['steps'][2]["source_path"] == "{{outputs.resolve_files.result.rig_path}}"
    assert compare["parameters"]["cache_group"] == "{{outputs.check_hierarchy_pre.result.active_rig_root}}"

    public_ids = {item["workflow_id"] for item in workflow_engine.list_workflows()
                  if item["status"] == "active"}
    assert "tex_to_rig_geometry" not in public_ids
    assert public_ids == {"blender_to_maya_full_build", "rig_master_to_proxy_rig"}


def test_post_hierarchy_reports_orig_without_repair_retry_or_blocking():
    workflow = workflow_engine.compile_workflow(workflow_engine.load_workflow("tex_to_rig_verify_and_sync"), {"mode": "geometry"})
    step = next(item for item in workflow["steps"] if item["step_id"] == "check_hierarchy_post")
    assert step["parameters"]["block_on_fail"] is False
    assert step["parameters"]["check_orig_meshes"] is True
    assert "failure_policy" not in step


def _receipt(api_id: str, status: str, output: dict | None = None) -> dict:
    return {
        "api_id": api_id,
        "status": status,
        "output": output or {},
        "error": "fixture failure" if status != "SUCCESS" else "",
    }


def _run_chain(tmp_path, steps, results):
    calls = []

    class Worker:
        def run_api(self, payload):
            calls.append(payload)
            result = results[len(calls) - 1]
            return {
                "status": result["status"],
                "detail": json.dumps(result),
            }

    payload = {
        "task_id": "failure-policy-test",
        "workflow_id": "failure-policy-test",
        "project": "default",
        "asset_name": "fixture",
        "source_path": "",
        "run_dir": str(tmp_path),
        "suppress_report": True,
        "api_chain": steps,
    }
    with patch.object(tasks, "_create_worker", return_value=Worker()), \
         patch.object(tasks, "_open_source_file", return_value=(True, "")), \
         patch.object(tasks, "_get_audit_path", return_value=tmp_path / "audit.jsonl"), \
         patch.object(tasks, "_update_progress"), \
         patch.object(tasks, "publish_event"):
        return tasks.execute_api_chain.run(payload), calls


def test_repair_then_retry_recovers_once(tmp_path):
    check_id = "pipeline.pipeline.resolve_asset_files"
    repair_id = "pipeline.pipeline.resolve_asset_files"
    steps = [{
        "step_id": "check",
        "api_id": check_id,
        "parameters": {},
        "failure_policy": {
            "action": "repair_then_retry",
            "repair_step": {
                "api_id": repair_id,
                "parameters": {"check_result": "{{outputs.__failed__.result}}"},
            },
            "max_attempts": 1,
            "on_exhausted": "needs_attention",
        },
    }]
    result, calls = _run_chain(tmp_path, steps, [
        _receipt(check_id, "AUDIT_FAILED", {"result": {"issue": "minor"}}),
        _receipt(repair_id, "SUCCESS", {"fixed": True}),
        _receipt(check_id, "SUCCESS", {"result": {"passed": True}}),
    ])

    assert result["status"] == "SUCCESS"
    assert [item["task_id"] for item in calls] == [
        "failure-policy-test_s0",
        "failure-policy-test_s0_repair",
        "failure-policy-test_s0",
    ]
    assert calls[1]["api_params"]["check_result"] == {"issue": "minor"}
    recovery = result["chain_results"][0]["failure_policy"]
    assert recovery["initial_status"] == "AUDIT_FAILED"
    assert recovery["repair_status"] == "SUCCESS"
    assert recovery["retry_status"] == "SUCCESS"
    assert recovery["recovered"] is True


@pytest.mark.parametrize(
    "action,expected_status,expected_calls",
    [
        ("abort", "CHAIN_ABORTED", 1),
        ("needs_attention", "CHAIN_NEEDS_ATTENTION", 1),
        ("warn_continue", "SUCCESS_WITH_WARNINGS", 2),
    ],
)
def test_explicit_failure_actions(tmp_path, action, expected_status, expected_calls):
    steps = [
        {
            "step_id": "first",
            "api_id": "pipeline.pipeline.resolve_asset_files",
            "parameters": {},
            "failure_policy": {"action": action},
        },
        {
            "step_id": "second",
            "api_id": "pipeline.pipeline.resolve_asset_files",
            "parameters": {},
        },
    ]
    result, calls = _run_chain(tmp_path, steps, [
        _receipt("pipeline.pipeline.resolve_asset_files", "ERROR"),
        _receipt("pipeline.pipeline.resolve_asset_files", "SUCCESS"),
    ])

    assert result["status"] == expected_status
    assert len(calls) == expected_calls
    if action == "warn_continue":
        assert result["warnings"][0]["action"] == "warn_continue"


def test_successful_compare_with_differences_does_not_block_requested_save(tmp_path):
    """Differences are API output, not an extra AI or zero-difference gate."""
    compiled = workflow_engine.compile_workflow(
        workflow_engine.load_workflow("tex_to_rig_verify_and_sync"),
        {"mode": "geometry"})
    steps = compiled["steps"][-2:]
    compare_id, save_id = (step["api_id"] for step in steps)
    # The earlier chain has already bound the source/target templates.
    steps[0]["parameters"] = {"input_source": "source.abc", "cache_group": "|cache"}
    differences = {"matched_different": 2, "only_source": 1,
                   "only_target": 3, "blocking": 2, "output_path": "compare.json"}
    result, calls = _run_chain(tmp_path, steps, [
        _receipt(compare_id, "SUCCESS", differences),
        _receipt(save_id, "SUCCESS", {"output_path": str(tmp_path / "result.ma")}),
    ])
    assert result["status"] == "SUCCESS"
    assert len(calls) == 2
    assert json.loads(result["chain_results"][0]["detail"])["output"] == differences


def test_failed_compare_stops_before_save_without_automatic_repair(tmp_path):
    compiled = workflow_engine.compile_workflow(
        workflow_engine.load_workflow("tex_to_rig_verify_and_sync"),
        {"mode": "geometry"})
    steps = compiled["steps"][-2:]
    steps[0]["parameters"] = {"input_source": "source.abc", "cache_group": "|cache"}
    result, calls = _run_chain(tmp_path, steps, [
        _receipt(steps[0]["api_id"], "ERROR"),
    ])
    assert result["status"] == "CHAIN_ABORTED"
    assert len(calls) == 1


def test_reported_orig_problems_continue_through_save_without_repair(tmp_path):
    compiled = workflow_engine.compile_workflow(
        workflow_engine.load_workflow('tex_to_rig_verify_and_sync'), {'mode': 'geometry'})
    steps = compiled['steps'][-4:]
    steps[1]['parameters'] = {'target_group': '|cache'}
    steps[2]['parameters'] = {'input_source': 'source.abc', 'cache_group': '|cache'}
    issue = {'passed': False, 'invalid_orig_count': 1,
             'orig_models': [{'model': '|cache|body', 'orig_count': 0, 'passed': False}]}
    receipts = [_receipt(step['api_id'], 'SUCCESS', issue if i == 0 else {})
                for i, step in enumerate(steps)]
    receipts[-1]['output'] = {'output_path': str(tmp_path / 'saved.ma')}
    result, calls = _run_chain(tmp_path, steps, receipts)
    assert result['status'] == 'SUCCESS'
    assert [step['step_id'] for step in steps] == ['check_hierarchy_post', 'fix_shapes', 'verify', 'save']
    assert len(calls) == 4
    assert json.loads(result['chain_results'][0]['detail'])['output'] == issue
