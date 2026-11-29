"""Shared test guards for the CGI suite."""
import time

import pytest

from cgi_pipeline.core import service_manager


@pytest.fixture(autouse=True)
def _no_real_audit_cleanup(monkeypatch):
    """execute_api_tool schedules the 30-day audit cleanup on the real repository; mark it as
    just run so no test prunes the real audit/ folder (PL360). A test that exercises the
    scheduler sets _audit_cleanup_last itself."""
    monkeypatch.setattr(service_manager, "_audit_cleanup_last", time.time() + 10 ** 9)
