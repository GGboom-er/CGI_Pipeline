"""Stage a DCC scene using the same provenance and collision rules as workflow inputs."""

from pathlib import Path
import time

from .maya_ocio import OcioPreparationError, prepare_maya_ocio

from cgi_pipeline.contracts import make_api_receipt
from cgi_pipeline.core.scene_session import _stage
from cgi_pipeline.core.workspace import WorkspaceError


def execute(params, context):
    started = time.perf_counter()
    api_id = context.extras['_api_id']
    version = context.extras['_api_version']
    source = Path(params['source_path'])
    if not context.run_dir or not context.extras.get('workspace_id'):
        return make_api_receipt(api_id, version, 'BLOCKED', started,
                                error='暂存场景需要已绑定的 CGI 工作区。')
    if not source.is_absolute() or source.suffix.lower() not in {'.blend', '.ma', '.mb'}:
        return make_api_receipt(api_id, version, 'ERROR', started,
                                error_code='WORKSPACE_SOURCE_INVALID',
                                error='source_path 必须是 .blend、.ma 或 .mb 文件的绝对路径。')

    prepare_ocio = params.get('prepare_maya_ocio', False)
    if prepare_ocio and source.suffix.lower() != '.ma':
        return make_api_receipt(api_id, version, 'BLOCKED', started,
                                error_code='WORKSPACE_OCIO_FORMAT_UNSUPPORTED',
                                error='OCIO 开场准备适用于 Maya ASCII（.ma）。')

    run_dir = Path(context.run_dir).resolve()
    resolved_source = source.resolve()
    try:
        staged, copied = _stage(str(resolved_source), run_dir)
        target = Path(staged).resolve()
        if not target.is_relative_to(run_dir):
            raise WorkspaceError('WORKSPACE_STAGE_FAILED', '暂存副本不在本次 CGI 工作区。')
    except WorkspaceError as exc:
        return make_api_receipt(api_id, version, 'ERROR', started, error_code=exc.code,
                                error=str(exc), recovery_hint='核对源场景、工作区归属和来源记录。')

    output = {'source_path': str(resolved_source), 'staged_path': str(target), 'copied': copied}
    artifacts = [str(target)]
    if prepare_ocio:
        try:
            output.update(prepare_maya_ocio(target, resolved_source, run_dir, context.project))
        except OcioPreparationError as exc:
            return make_api_receipt(api_id, version, 'BLOCKED', started, output=output,
                                    artifacts=artifacts, error_code=exc.code, error=str(exc))
        except (OSError, WorkspaceError) as exc:
            return make_api_receipt(api_id, version, 'ERROR', started, output=output,
                                    artifacts=artifacts, error_code='WORKSPACE_STAGE_FAILED',
                                    error=f'无法生成或记录 OCIO 开场副本：{exc}')
        if output['open_path'] != str(target):
            artifacts.append(output['open_path'])
    return make_api_receipt(api_id, version, 'SUCCESS', started, output=output, artifacts=artifacts)
