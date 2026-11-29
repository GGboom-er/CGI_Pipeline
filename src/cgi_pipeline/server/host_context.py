"""Trusted workspace selection from the native HTTP or dedicated stdio host."""

from __future__ import annotations

import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import time

from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.dependencies import get_http_request
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from cgi_pipeline.core.workspace_storage import validate_namespace


_CLAIM = 'cgi_host_connection'
_BEARER = re.compile(r'[A-Za-z0-9_-]{32,256}\Z')
_GRANTS_ENV = 'CGI_MCP_HTTP_GRANTS_FILE'


class WorkspaceBinding(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    project: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$')
    workspace_project: str
    workspace_id: str = Field(pattern=r'^[A-Za-z0-9_-]{1,128}$')
    business_task_id: str | None = Field(default=None, pattern=r'^[A-Za-z0-9_-]{1,128}$')
    maya_session_id: str | None = Field(default=None, min_length=1, max_length=256)

    @field_validator('workspace_project')
    @classmethod
    def validate_storage_namespace(cls, value):
        return validate_namespace(value)


class WorkflowGrant(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    workflow_id: str = Field(pattern=r'^[A-Za-z0-9_-]{1,128}$')
    source_path: str
    extra_params: dict = Field(default_factory=dict)

    @field_validator('source_path')
    @classmethod
    def require_absolute_source(cls, value):
        if value and not Path(value).is_absolute():
            raise ValueError('Workflow grants require an absolute source path.')
        return value


class HostConnection(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    user_id: str = Field(min_length=1, max_length=128)
    client_id: str = Field(min_length=1, max_length=128)
    connection_id: str = Field(min_length=1, max_length=128)
    expires_at: int
    binding: WorkspaceBinding | None = None
    workflows: list[WorkflowGrant] = Field(default_factory=list)

    @field_validator('workflows')
    @classmethod
    def unique_workflows(cls, values):
        if len({grant.workflow_id for grant in values}) != len(values):
            raise ValueError('Grant one authorized input set per workflow.')
        return values

    def workflow(self, workflow_id):
        return next((grant for grant in self.workflows if grant.workflow_id == workflow_id), None)


class HostConnectionVerifier(TokenVerifier):
    """Verify a provisioned, short-lived bearer using FastMCP's HTTP auth.

    The trusted local launcher stores hashes only and issues a new bearer for
    each authorized workspace selection. Removing an entry revokes it on the
    next request, including requests on an established client connection.
    """

    def __init__(self, grants_file: Path):
        super().__init__()
        if not grants_file.is_absolute():
            raise ValueError(f'{_GRANTS_ENV} must be an absolute path.')
        self.grants_file = grants_file

    def _grant(self, fingerprint):
        try:
            records = json.loads(self.grants_file.read_text(encoding='utf-8'))['grants']
            grant = HostConnection.model_validate(records[fingerprint], strict=True)
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return grant if grant.expires_at > time.time() else None

    async def verify_token(self, token: str) -> AccessToken | None:
        if not _BEARER.fullmatch(token):
            return None
        fingerprint = sha256(token.encode('ascii')).hexdigest()
        grant = await asyncio.to_thread(self._grant, fingerprint)
        if grant is None:
            return None
        return AccessToken(token=token, client_id=grant.client_id, scopes=[],
                           expires_at=grant.expires_at, claims={_CLAIM: grant.model_dump()})


def configured_http_verifier():
    filename = os.environ.get(_GRANTS_ENV)
    return HostConnectionVerifier(Path(filename)) if filename else None


def http_request():
    try:
        return get_http_request()
    except RuntimeError:
        return None


def authenticated_connection(request=None):
    request = request if request is not None else http_request()
    user = request.scope.get('user') if request is not None else None
    if isinstance(user, AuthenticatedUser) and (grant := getattr(user.access_token, 'claims', {}).get(_CLAIM)):
        return HostConnection.model_validate(grant)
    return None


def shared_selection():
    """Return the shared HTTP gate and its request-local verified selection."""
    request = http_request()
    if request is None:
        return False, None
    connection = authenticated_connection(request)
    return bool(connection or os.environ.get(_GRANTS_ENV)), connection.binding if connection else None


def work_order_context():
    """Return whether strict order selection applies and the trusted selection."""
    if http_request() is not None:
        return shared_selection()
    if os.environ.get('CGI_MCP_REQUIRE_WORK_ORDER') != '1':
        return False, None
    try:
        return True, WorkspaceBinding(
            project=os.environ.get('CGI_WORKFLOW_TARGET_PROJECT', 'default').strip(),
            workspace_project=os.environ.get('CGI_MAYA_TARGET_PROJECT', '').strip(),
            workspace_id=os.environ.get('CGI_MAYA_TARGET_WORKSPACE_ID', '').strip(),
            business_task_id=os.environ.get('CGI_WORKFLOW_TARGET_BUSINESS_TASK_ID', '').strip() or None,
        )
    except (ValidationError, ValueError):
        return True, None
