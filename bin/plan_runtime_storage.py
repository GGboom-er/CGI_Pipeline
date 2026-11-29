"""Plan and explicitly apply a cold Brain-root rebase of the CGI storage map."""
import argparse
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

from manage_brain_runtime import (
    Deployment, RUNTIME_LOCATION, SOURCE, brain_directory, check_cold,
    deployment_lock, environment, local_destination, read_json, run_json,
)


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def sha256(value):
    return hashlib.sha256(value).hexdigest() if value is not None else None


def snapshot(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def target_map(new):
    return local_destination(new / RUNTIME_LOCATION / "storage_map.json")


def storage_plan(old, new, source):
    if (not old.is_absolute() or old.resolve() != old or old.is_relative_to(new)
            or new.is_relative_to(old)):
        raise ValueError("须明确指定两个不同且互不包含的 Brain 绝对根。")
    target = target_map(new)
    if not source.is_absolute() or source.resolve() != source or source == target:
        raise ValueError("须指定独立且不重定向的旧映射原件。")
    original_bytes = source.read_bytes()
    original = json.loads(original_bytes.decode("utf-8-sig"))
    if not isinstance(original, dict) or original.get("schema_version") != 1:
        raise ValueError("须使用登记的 CGI storage_map schema 1。")
    target_bytes = snapshot(target)
    target_conflict = target_bytes is not None and target_bytes != original_bytes
    external = set()

    def rebase(value):
        path = Path(value)
        if not path.is_absolute():
            raise ValueError("原映射包含相对路径。")
        if not path.is_relative_to(old):
            external.add(str(path))
            return value
        target = new / path.relative_to(old)
        local_destination(target)
        return str(target)

    proposed = {**original}
    for field in ("tasks", "projects"):
        proposed[field] = {key: rebase(value) for key, value in original.get(field, {}).items()}
    proposed["workspaces"] = [{**row, "path": rebase(row["path"])} for row in original.get("workspaces", [])]
    proposed["audit_roots"] = [rebase(value) for value in original.get("audit_roots", [])]
    proposed["migrations"] = [{**row, "target": rebase(row["target"])} for row in original.get("migrations", [])]
    for folder in (Path("project"), RUNTIME_LOCATION):
        alias = {"source": str(old / folder), "target": str(new / folder)}
        existing = next((row for row in proposed["migrations"] if Path(row["source"]) == Path(alias["source"])), None)
        if existing is None:
            proposed["migrations"].append(alias)
        elif Path(existing["target"]) != Path(alias["target"]):
            raise ValueError(f"旧根已登记为其他迁移目标：{alias['source']}")

    missing, mismatches, seen, states = [], [], set(), []
    for row in proposed["workspaces"]:
        identity = (row["project"], row["workspace_id"])
        if not all(isinstance(value, str) and value for value in identity):
            raise ValueError("原表包含无效工作区身份。")
        if identity in seen:
            raise ValueError(f"原表存在重复工作区：{identity}")
        seen.add(identity)
        root = Path(row["path"])
        if not root.is_relative_to(new):
            continue
        path = local_destination(root / ".info/run_state.json")
        try:
            state_bytes = path.read_bytes()
            state = json.loads(state_bytes.decode("utf-8-sig"))
        except FileNotFoundError:
            missing.append(identity)
            continue
        except (OSError, ValueError):
            mismatches.append(identity)
            continue
        if not isinstance(state, dict) or (state.get("project"), state.get("wf_id")) != identity:
            mismatches.append(identity)
            continue
        states.append([*identity, sha256(state_bytes)])
    binding = {"source": str(source), "old_root": str(old), "new_root": str(new),
               "source_sha256": sha256(original_bytes), "target_before_sha256": sha256(target_bytes),
               "proposed_sha256": sha256(json_bytes(proposed)), "verified_workspace_states": sorted(states)}
    return {"status": "PLAN_PENDING" if missing or mismatches or external or target_conflict else "PLAN_VALIDATED",
            **binding, "plan_fingerprint": sha256(json_bytes(binding)), "target_map_conflict": target_conflict,
            "planned_workspace_count": len(seen), "missing_workspace_metadata": missing,
            "workspace_identity_mismatches": mismatches, "external_targets_require_confirmation": sorted(external),
            "proposed_map": proposed}


def atomic_write(path, value):
    local_destination(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = local_destination(path.with_name(f".map-{uuid4().hex}.tmp"))
    try:
        with temporary.open("xb") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def sealed_backup(path, value):
    local_destination(path)
    existing = snapshot(path)
    if existing is None:
        atomic_write(path, value)
    elif existing != value:
        raise ValueError("存量映射备份与计划不符。")


def cold(deployment):
    settings = deployment.settings()
    local_destination(deployment.active)
    release = SOURCE
    if deployment.active.exists():
        current = deployment.current()
        if current["port"] != settings["port"]:
            raise ValueError("活动指针与本机端口不匹配。")
        release = deployment.manifest(current["release"])[0]
    check_cold(deployment, release, settings)
    gui_markers = ('projects/*/*/.info/gui_sessions/active.json',
                   'projects/*/*/*/.info/gui_sessions/active.json', 'runs/*/.info/gui_sessions/active.json')
    markers = [local_destination(path) for pattern in gui_markers for path in deployment.root.glob(pattern)]
    if markers:
        probe = ("import json; from cgi_pipeline.capabilities.pipeline.gui_session.handler "
                 "import list_sessions, STOPPED; "
                 "print(json.dumps(all(row['state'] in STOPPED for row in list_sessions(reconcile=False))))")
        if run_json([str(settings['python']), '-P', '-B', '-c', probe],
                    environment(deployment, release, settings)) is not True:
            raise RuntimeError("存在未结束或状态未知的托管 Maya，未修改存量映射。")


BINDING_FIELDS = ("source", "old_root", "new_root", "source_sha256", "target_before_sha256",
                  "proposed_sha256", "verified_workspace_states")


def update_storage(old, new, source, expected, *, rollback=False):
    if len(expected) != 64 or any(char not in "0123456789abcdef" for char in expected):
        raise ValueError("须提供预检回执中的完整计划指纹。")
    if not rollback:
        plan = storage_plan(old, new, source)
        if plan["status"] == "PLAN_PENDING":
            return plan
        if plan["plan_fingerprint"] != expected:
            raise ValueError("存量映射计划已变化，请重新预检。")

    deployment = Deployment(new)
    root = local_destination(deployment.directory / "storage_map_backups")
    backup = local_destination(root / f"{expected}.before.json")
    seal = local_destination(root / f"{expected}.plan.json")
    target = target_map(new)
    cold(deployment)
    with deployment_lock(deployment):
        cold(deployment)
        if rollback:
            binding = read_json(seal)
            before = backup.read_bytes()
            if (sha256(json_bytes(binding)) != expected or
                    (binding["source"], binding["old_root"], binding["new_root"]) != (str(source), str(old), str(new)) or
                    sha256(before) != binding["source_sha256"] or
                    sha256(snapshot(target)) != binding["proposed_sha256"]):
                raise ValueError("映射或备份已变化，未回退。")
            if binding["target_before_sha256"] is None:
                target.unlink()
            elif binding["target_before_sha256"] == sha256(before):
                atomic_write(target, before)
            else:
                raise ValueError("备份与原目标映射不符，未回退。")
            status = "ROLLED_BACK"
        else:
            plan = storage_plan(old, new, source)
            if plan["status"] != "PLAN_VALIDATED" or plan["plan_fingerprint"] != expected:
                raise ValueError("存量映射计划已变化，请重新预检。")
            binding = {key: plan[key] for key in BINDING_FIELDS}
            before = source.read_bytes()
            if sha256(before) != binding["source_sha256"]:
                raise ValueError("旧映射已变化，请重新预检。")
            sealed_backup(backup, before)
            sealed_backup(seal, json_bytes(binding))
            if (sha256(source.read_bytes()) != binding["source_sha256"] or
                    sha256(snapshot(target)) != binding["target_before_sha256"]):
                raise ValueError("源或目标映射已变化，未写入目标。")
            atomic_write(target, json_bytes(plan["proposed_map"]))
            status = "APPLIED"
        target_sha256 = sha256(snapshot(target))
    return {"status": status, "plan_fingerprint": expected, "target": str(target),
            "source_sha256": binding["source_sha256"], "target_sha256": target_sha256, "backup": str(backup)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old_brain_root", type=Path)
    parser.add_argument("new_brain_root", type=Path)
    parser.add_argument("--source-map", type=Path, help="保全的旧 storage_map.json 原件")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="冷部署时应用已核验的计划")
    action.add_argument("--rollback", action="store_true", help="冷部署时恢复该计划应用前的目标状态")
    parser.add_argument("--expected-plan", help="预检回执中的 plan_fingerprint")
    args = parser.parse_args()
    changing = args.apply or args.rollback
    if changing != bool(args.expected_plan):
        parser.error("--apply 或 --rollback 与 --expected-plan 须同时指定")
    try:
        new = brain_directory(args.new_brain_root)
        old = args.old_brain_root
        source = args.source_map or old / RUNTIME_LOCATION / "storage_map.json"
        result = (update_storage(old, new, source, args.expected_plan, rollback=args.rollback) if changing else
                  storage_plan(old, new, source))
    except (ValueError, OSError, KeyError, TypeError, AttributeError, RuntimeError) as exc:
        result = {"status": "ERROR", "error": str(exc)}
    print(json.dumps(result, ensure_ascii=True))
    return int(result["status"] == "ERROR" or changing and result["status"] == "PLAN_PENDING")


if __name__ == "__main__":
    raise SystemExit(main())
