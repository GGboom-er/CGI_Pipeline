"""Regression coverage for the generated CGI governance checker."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


from cgi_pipeline.server.public_surface import EXPOSED_TOOLS


ROOT = Path(__file__).resolve().parents[1]


def test_pipeline_governance_accepts_shared_cores_and_registered_facades():
    completed = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "check_pipeline_governance.py")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert f"exposed_tools={len(EXPOSED_TOOLS)} " in completed.stdout
    assert "RESULT: PASS" in completed.stdout
