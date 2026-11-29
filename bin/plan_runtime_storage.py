"""Preview rebasing a registered CGI storage map, without copying business files."""
import argparse
import json
from pathlib import Path

from manage_brain_runtime import RUNTIME_LOCATION, brain_directory, local_destination, read_json


def storage_plan(old, new, source):
    if not old.is_absolute() or old == new:
        raise ValueError("须明确指定两个不同的 Brain 绝对根。")
    original = read_json(source)
    if original.get("schema_version") != 1:
        raise ValueError("须使用登记的 CGI storage_map schema 1。")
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

    missing, mismatches, seen = [], [], set()
    for row in proposed["workspaces"]:
        identity = (row["project"], row["workspace_id"])
        if identity in seen:
            raise ValueError(f"原表存在重复工作区：{identity}")
        seen.add(identity)
        path = Path(row["path"]) / ".info/run_state.json"
        try:
            state = read_json(path)
        except FileNotFoundError:
            missing.append(identity)
            continue
        except (OSError, ValueError):
            mismatches.append(identity)
            continue
        if (state.get("project"), state.get("wf_id")) != identity:
            mismatches.append(identity)
    return {"status": "PLAN_PENDING" if missing or mismatches or external else "PLAN_VALIDATED",
            "source": str(source), "old_root": str(old), "new_root": str(new),
            "planned_workspace_count": len(seen), "missing_workspace_metadata": missing,
            "workspace_identity_mismatches": mismatches, "external_targets_require_confirmation": sorted(external),
            "proposed_map": proposed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old_brain_root", type=Path)
    parser.add_argument("new_brain_root", type=Path)
    parser.add_argument("--source-map", type=Path, help="保全的旧 storage_map.json 原件")
    args = parser.parse_args()
    try:
        new = brain_directory(args.new_brain_root)
        old = args.old_brain_root
        source = args.source_map or old / RUNTIME_LOCATION / "storage_map.json"
        result = storage_plan(old, new, source)
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
        result = {"status": "ERROR", "error": str(exc)}
    print(json.dumps(result, ensure_ascii=True))
    return int(result["status"] == "ERROR")


if __name__ == "__main__":
    raise SystemExit(main())
