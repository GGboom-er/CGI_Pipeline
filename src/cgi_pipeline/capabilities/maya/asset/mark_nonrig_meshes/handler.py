import json
from pathlib import Path
import time
from cgi_pipeline.contracts import make_api_receipt


def execute(params, context):
    import maya.cmds as cmds
    started = time.perf_counter()
    paths = params.get('meshes')
    result_file = params.get('compare_result_path')
    if (paths is None) == (not result_file):
        raise ValueError('Supply exactly one of meshes and compare_result_path.')
    if result_file:
        report = Path(result_file)
        if (not context.run_dir or not context.extras.get('workspace_id') or
                not report.is_absolute() or not report.resolve().is_relative_to(Path(context.run_dir).resolve())):
            raise ValueError('The comparison report must be inside the current workspace.')
        document = json.loads(report.read_text(encoding='utf-8'))
        paths = document.get('nonrig_meshes')
        if document.get('schema_version') != 'compare_result.v1' or not isinstance(paths, list):
            raise ValueError('Expected a comparison report with nonrig_meshes.')
        scene = cmds.file(query=True, sceneName=True)
        target = (document.get('inputs') or {}).get('input_target')
        if not scene or not target or Path(scene).resolve() != Path(target).resolve():
            raise ValueError('The comparison report was made against a different scene.')
    for path in paths:
        if (not isinstance(path, str) or not path.startswith('|') or
                cmds.ls(path, long=True, type='mesh') != [path]):
            raise ValueError(f'Expected an exact existing mesh shape path: {path}')
    if paths:
        if cmds.objExists('NoneRig'):
            if cmds.nodeType('NoneRig') != 'displayLayer':
                raise ValueError('NoneRig exists and is not a display layer')
        else:
            cmds.createDisplayLayer(name='NoneRig', empty=True)
        cmds.editDisplayLayerMembers('NoneRig', *paths, noRecurse=True)
    return make_api_receipt(context.extras['_api_id'], context.extras['_api_version'], 'SUCCESS',
                            started, output={'marked': len(paths), 'layer': 'NoneRig' if paths else ''})
