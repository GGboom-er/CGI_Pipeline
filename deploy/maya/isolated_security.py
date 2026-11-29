"""Prepare a fresh managed Maya profile with explicitly approved plugin paths."""
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path


DEPLOYMENT = Path(__file__).resolve().parents[2]
_data_root = Path(os.environ.get("CGI_DATA_ROOT") or DEPLOYMENT)
if not _data_root.is_absolute():
    raise ValueError("CGI_DATA_ROOT must be absolute")
REPO = _data_root.resolve()


def prepare(profile, package_ids, maya_version="2025"):
    profile = Path(profile).resolve()
    if not any(profile.is_relative_to((REPO / root).resolve()) for root in ("projects", "runs", "runtime/slots")):
        raise ValueError("Maya profile must be inside a managed task workspace")
    if not str(maya_version).isdigit():
        raise ValueError("Maya version must be numeric")
    if not isinstance(package_ids, (list, tuple)):
        raise ValueError("Approved package IDs must be a list")
    paths = []
    if package_ids:
        source = REPO.parents[2] / "DCC/maya/environment/scripts/notes_maya.py"
        spec = spec_from_file_location("notes_maya_trust_source", source)
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        paths = module.approved_plugin_dirs(package_ids, str(maya_version))
    plugin = (DEPLOYMENT / "src/cgi_pipeline/capabilities/maya/rig/maya_clean_skinweights/undoable_weights.py").resolve()
    plugin.relative_to(DEPLOYMENT.resolve())
    if not plugin.is_file():
        raise FileNotFoundError(str(plugin))
    if str(plugin.parent) not in paths:
        paths.append(str(plugin.parent))
    prefs = profile / str(maya_version) / "prefs" / "userPrefs.mel"
    if prefs.exists():
        current = prefs.read_text(encoding="utf-8")
        expected = [' -sva "SafeModeAllowedlistPaths" ' + json.dumps(Path(path).as_posix(), ensure_ascii=False)
                    for path in paths]
        lines = current.splitlines()
        resets = [i for i, line in enumerate(lines) if line.strip() == '-sa "SafeModeAllowedlistPaths"']
        end = next((i for i in range(resets[0] + 1, len(lines)) if lines[i].strip() == ';'), len(lines)) if len(resets) == 1 else 0
        if ('optionVar -version 3;' in lines and len(resets) == 1
                and all(line in lines[resets[0] + 1:end] for line in expected)):
            return {"profile": str(profile), "preferences": str(prefs), "trusted_plugin_dirs": paths,
                    "status": "existing"}
        raise FileExistsError("Refusing to change an existing Maya preference file: " + str(prefs))
    lines = ['//Maya Preference ' + str(maya_version) + ' (Release 1)',
             'optionVar -version 3;', 'optionVar -cat "Security"',
             ' -sa "SafeModeAllowedlistPaths"']
    lines.extend(' -sva "SafeModeAllowedlistPaths" ' + json.dumps(Path(path).as_posix(), ensure_ascii=False)
                 for path in paths)
    lines.extend([' -iv "SafeModeLogging" 1',
                  ' -sv "SafeModeLogDir" ' + json.dumps(profile.as_posix(), ensure_ascii=False), ' ;', ''])
    prefs.parent.mkdir(parents=True, exist_ok=True)
    with prefs.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write("\n".join(lines))
    return {"profile": str(profile), "preferences": str(prefs), "trusted_plugin_dirs": paths,
            "status": "created"}
