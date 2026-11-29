"""Last foreground use of a local Maya port, for idle detection of owned GUI sessions."""
from __future__ import annotations

import json
import time
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from filelock import FileLock

from cgi_pipeline.paths import REPOSITORY_ROOT


def _path(port, root=None) -> Path:
    return Path(root or REPOSITORY_ROOT) / 'runtime' / 'foreground' / f'maya-{int(port)}.json'


def touch(port, root=None) -> None:
    from cgi_pipeline.core.runtime_pool import _write_json
    path = _path(port, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(path, {'port': int(port), 'at': time.time()})


def last_use(port, root=None) -> float:
    try:
        value = json.loads(_path(port, root).read_text(encoding='utf-8')).get('at')
    except (OSError, ValueError, AttributeError):
        return 0.0
    return float(value) if isinstance(value, (int, float)) else 0.0


@lru_cache(maxsize=128)
def port_lock(port):
    path = _path(port).with_suffix('.lock')
    path.parent.mkdir(parents=True, exist_ok=True)
    return FileLock(str(path))


@contextmanager
def dispatch(port, maintenance=False):
    if not maintenance:
        touch(port)
    with port_lock(port):
        try:
            yield
        finally:
            if not maintenance:
                touch(port)
