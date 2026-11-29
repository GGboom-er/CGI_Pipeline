"""Stable paths for the source package and repository-owned data."""

import os
from pathlib import Path


PACKAGE_ROOT = Path(__file__).resolve().parent
SOURCE_ROOT = PACKAGE_ROOT.parent
DEPLOYMENT_ROOT = PACKAGE_ROOT.parents[1]
# A frozen release can use the existing canonical business roots directly.
# Do not use junctions: workspace ownership intentionally refuses linked roots.
_data_root = os.environ.get('CGI_DATA_ROOT', '')
_brain_root = DEPLOYMENT_ROOT.parent.parent.parent.parent
_brain_runtime = _brain_root / 'system' / 'runtime' / 'cgi'
if (not _data_root and DEPLOYMENT_ROOT.relative_to(DEPLOYMENT_ROOT.anchor).parts[-4:]
        == ('tools', 'pipeline', 'cgi', 'cgiPipeline') and _brain_runtime.is_dir()):
    _data_root = str(_brain_runtime)
if _data_root and not Path(_data_root).is_absolute():
    raise ValueError('CGI_DATA_ROOT must be an absolute existing directory')
REPOSITORY_ROOT = Path(_data_root).resolve() if _data_root else DEPLOYMENT_ROOT
if not REPOSITORY_ROOT.is_dir():
    raise ValueError('CGI_DATA_ROOT must be an absolute existing directory')
CAPABILITIES_ROOT = PACKAGE_ROOT / "capabilities"
CONFIG_ROOT = DEPLOYMENT_ROOT / "config"
WORKFLOWS_ROOT = DEPLOYMENT_ROOT / "workflows"
INTEGRATIONS_ROOT = DEPLOYMENT_ROOT / "integrations"


def ipc_root(project_root: str | Path = REPOSITORY_ROOT) -> Path:
    """Retain the deployed project root used by background host adapters."""
    return Path(project_root) / "ipc"
