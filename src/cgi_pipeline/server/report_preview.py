"""Read-only HTML previews of generated Proxy Rig reports, never arbitrary files."""
from __future__ import annotations

import json
from pathlib import Path

from starlette.responses import FileResponse, PlainTextResponse
from starlette.routing import Route

from cgi_pipeline.paths import REPOSITORY_ROOT


def report_routes(root=None):
    projects = (Path(root or REPOSITORY_ROOT) / 'projects').resolve()

    def show(request):
        relative = request.path_params['relative_path']
        # Reject traversal and Windows path syntax before resolving links/junctions.
        if '\\' in relative or ':' in relative or any(p in ('', '.', '..') for p in relative.split('/')):
            return PlainTextResponse('Report not found', status_code=404)
        target = (projects / relative).resolve()
        metadata = target.with_suffix('.json')
        if (not target.is_relative_to(projects) or not target.name.endswith('_report.html')
                or not metadata.resolve().is_relative_to(projects)):
            return PlainTextResponse('Report not found', status_code=404)
        try:
            model = json.loads(metadata.read_text(encoding='utf-8'))
            valid = (isinstance(model, dict) and model.get('schema_version') == 1
                     and isinstance(model.get('character'), str)
                     and isinstance(model.get('views'), dict)
                     and isinstance(model.get('review'), dict)
                     and isinstance(model.get('output_path'), str)
                     and Path(model['output_path']).resolve().is_relative_to(projects))
            if not valid or not target.is_file():
                return PlainTextResponse('Report not found', status_code=404)
        except (OSError, ValueError, TypeError):
            return PlainTextResponse('Report not found', status_code=404)
        # The report needs inline styles, image data and its local comparison UI.
        # Its opaque sandbox origin cannot call the MCP control/operation surface.
        return FileResponse(target, media_type='text/html; charset=utf-8', headers={
            'Content-Disposition': 'inline',
            'Cache-Control': 'no-store',
            'X-Content-Type-Options': 'nosniff',
            'Referrer-Policy': 'no-referrer',
            'Content-Security-Policy': "sandbox allow-scripts; default-src 'none'; img-src data:; "
                "style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'none'; "
                "base-uri 'none'; form-action 'none'",
        })

    return [Route('/reports/proxy/{relative_path:path}', show, methods=['GET', 'HEAD'])]
