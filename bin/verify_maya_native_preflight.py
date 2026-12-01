"""Check a sealed release's Maya imports in mayapy without opening a DCC."""

from hashlib import sha256
from importlib import import_module
from importlib.util import find_spec
import json
import os
from pathlib import Path
from platform import python_version
import sys
from tempfile import TemporaryDirectory


def verify(release):
    maya = find_spec("maya")
    if (Path(sys.executable).name.lower() not in ("mayapy.exe", "mayapy") or maya is None
            or not maya.origin or not Path(maya.origin).resolve().is_relative_to(Path(sys.executable).resolve().parent.parent)):
        raise RuntimeError("预检必须在已安装的 Maya 原生 mayapy 中执行。")
    release = Path(release).resolve(strict=True)
    manifest_path = release / "release_manifest.json"
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    dependency = Path(manifest["dependency_root"]).resolve(strict=True)
    source = (release / "src").resolve(strict=True)
    data_root = Path(manifest["data_root"]).resolve(strict=True)
    sys.path.insert(0, str(source))

    with TemporaryDirectory(prefix="cgi-mayapy-preflight-") as temporary:
        sandbox = Path(temporary).resolve()
        isolated_data = sandbox / "data"
        workspace = sandbox / "tasks" / "P046-NATIVE" / "work" / "cgi"
        state_dir = workspace / ".info"
        state_dir.mkdir(parents=True)
        isolated_data.mkdir()
        (isolated_data / "storage_map.json").write_text(
            json.dumps({"schema_version": 1, "tasks": {"P046-NATIVE": str(workspace)}}), encoding="utf-8"
        )
        (state_dir / "run_state.json").write_text(
            json.dumps({"wf_id": "P046-NATIVE", "project": "default", "business_task_id": "P046-NATIVE"}),
            encoding="utf-8",
        )
        os.environ["CGI_DATA_ROOT"] = str(isolated_data)

        # An already-open Maya binds the release before seeing service-only packages.
        from cgi_pipeline.catalog import snapshot
        from cgi_pipeline.core import runtime_version
        from cgi_pipeline.hosts.maya.release_binding import bind_release

        binding = bind_release(source, isolated_data, runtime_version.LOADED_VERSION, snapshot()[1])
        if "psutil" in sys.modules:
            raise RuntimeError("Maya foreground binding imported the CGI service's process dependency.")
        foreground = import_module("cgi_pipeline.capabilities.maya.asset.maya_get_scene_info.maya_get_scene_info")
        if not callable(foreground.execute):
            raise RuntimeError("Maya foreground scene reader is unavailable.")

        sys.path.insert(1, str(dependency))
        import beartype
        import filelock
        from cgi_pipeline.core.scene_files import is_managed_path
        from cgi_pipeline.core.workspace import _validate_run_identity

        handler_prefix = "cgi_pipeline.capabilities.maya.asset"
        handlers = {
            "open": import_module(f"{handler_prefix}.maya_open_scene.maya_open_scene"),
            "save": import_module(f"{handler_prefix}.save_scene.save_scene"),
        }
        imports = {module.__name__: str(Path(module.__file__).resolve()) for module in (beartype, filelock)}
        if not all(Path(path).is_relative_to(dependency) for path in imports.values()):
            raise RuntimeError("Maya dependencies were imported outside the published dependency root.")
        handler_paths = {}
        for action, module in handlers.items():
            path = Path(module.__file__).resolve()
            if not path.is_relative_to(source) or not callable(module.execute):
                raise RuntimeError(f"Maya {action} handler did not load from the published release.")
            handler_paths[action] = str(path)
        if not is_managed_path(workspace / "fixture.ma", isolated_data):
            raise RuntimeError("Maya did not validate the registered task workspace identity.")
        matched, _ = _validate_run_identity(workspace, "P046-NATIVE", "default", "P046-NATIVE")
        if matched != workspace:
            raise RuntimeError("Maya resolved the wrong registered task workspace.")
        (state_dir / "run_state.json").write_text(
            json.dumps({"wf_id": "../invalid", "project": "default"}), encoding="utf-8"
        )
        if is_managed_path(workspace / "fixture.ma", isolated_data):
            raise RuntimeError("Maya accepted invalid registered task workspace metadata.")
        lock = filelock.FileLock(workspace / "preflight.lock", timeout=0)
        with lock:
            if not lock.is_locked:
                raise RuntimeError("Maya failed to acquire the isolated test lock.")
            try:
                with filelock.FileLock(lock.lock_file, timeout=0):
                    raise RuntimeError("Two separate handles acquired one Maya test lock.")
            except filelock.Timeout:
                pass
        if lock.is_locked:
            raise RuntimeError("Maya failed to release the isolated test lock.")
        if "maya.standalone" in sys.modules:
            raise RuntimeError("Maya standalone was loaded during the import-only check.")

    return {
        "status": "PASS",
        "interpreter": sys.executable,
        "python": python_version(),
        "release": str(release),
        "release_manifest_sha256": sha256(manifest_bytes).hexdigest(),
        "published_source": manifest["source"],
        "data_root": str(data_root),
        "dependency_root": str(dependency),
        "imports": imports,
        "handlers": handler_paths,
        "registered_identity": True,
        "foreground_binding": binding["implementation_version"],
        "foreground_scene_reader": True,
        "invalid_metadata_rejected": True,
        "lock_acquired_exclusive_and_released": True,
        "maya_standalone_loaded": False,
    }


if __name__ == "__main__":
    print(json.dumps(verify(sys.argv[1])))
