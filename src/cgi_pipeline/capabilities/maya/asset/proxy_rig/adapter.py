"""Canonical receipt adapter for registered Proxy Rig modes."""
from cgi_pipeline.capabilities.runtime import execute_operation
from .proxy_rig import execute as implementation


def execute(params, context):
    return execute_operation(implementation, params, context)
