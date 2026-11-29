"""Browser links for generated reports; stdlib-only for DCC callers."""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import quote

from cgi_pipeline.paths import REPOSITORY_ROOT


def preview_url(path, *, root=None, port=None):
    projects = (Path(root or REPOSITORY_ROOT) / 'projects').resolve()
    target = Path(path).resolve()
    if not target.is_relative_to(projects) or not target.name.endswith('_report.html'):
        return None
    port = int(port or os.getenv('MCP_PORT', '8000'))
    return f'http://127.0.0.1:{port}/reports/proxy/' + quote(target.relative_to(projects).as_posix(), safe='/')
