# cgi_pipeline/core/code_reload.py
# ── 常驻 DCC 宿主的 capability 代码热重载 ──
#
# capability 代码在 DCC 进程内执行，而 warm pool 会复用该进程；进程只在首次
# import 时读文件，因此改完源码不处理就仍跑旧版（见 lesson L118）。
#
# 本模块提供两件事：
#   source_fingerprint()  —— 派活前算一次源码指纹，交给调度侧比对
#   evict_capability_modules() —— 在宿主进程内剔除 cgi_pipeline 模块
#
# 为什么剔除而不是 importlib.reload：reload 原地改模块对象，别处已绑走的旧函数
# 引用不会更新。CGI 的 catalog.load_handler 每次调用都重新 import_module，所以
# 从 sys.modules 剔除后下一次执行自然拿到全新模块，没有半新半旧的中间态。

import os
import sys
import importlib
import threading
import hashlib
from contextlib import contextmanager

# 只热重载第一方代码；bpy / maya.cmds 与已打开的场景是宿主自身状态，绝不能碰。
_RELOAD_PREFIX = 'cgi_pipeline.'

RELOAD_COMMAND = '__RELOAD__'

_foreground_version = None
_foreground_lock = threading.RLock()


def _refresh_foreground_capabilities():
    current = [name for name in list(sys.modules)
               if name == 'cgi_pipeline.capabilities'
               or name.startswith('cgi_pipeline.capabilities.')]
    # Drop stale timestamp-based bytecode, including same-size edits within a second.
    for name in current:
        cached = getattr(sys.modules[name], '__cached__', None)
        if cached and os.path.isfile(cached):
            os.remove(cached)
    # Capability modules import each other's functions; reload the closure together.
    for name in sorted(current, key=len, reverse=True):
        module = sys.modules.pop(name, None)
        parent_name, _, child = name.rpartition('.')
        parent = sys.modules.get(parent_name)
        if parent is not None and getattr(parent, child, None) is module:
            delattr(parent, child)
    importlib.invalidate_caches()


@contextmanager
def capability_session():
    """Pin the catalog and refresh capability code only on a published version.

    Publish implementation edits by bumping the manifest version and rebuilding
    the catalog. Framework changes require a controlled host restart.
    """
    from cgi_pipeline import catalog

    global _foreground_version
    with _foreground_lock:
        snapshot = catalog.snapshot()
        if snapshot[1] != _foreground_version:
            _refresh_foreground_capabilities()
            _foreground_version = snapshot[1]
        yield snapshot


def _source_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def source_fingerprint() -> str:
    """Hash first-party Python paths and contents, including framework modules.

    Timestamps and aggregate sizes cannot identify same-size edits, deployment
    tools preserving mtimes, or changes to a file older than the newest source.
    Unreadable source is an error rather than permission to reuse stale code.
    """
    root = _source_root()
    digest = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != '__pycache__')
        for name in sorted(filenames):
            if not name.endswith('.py'):
                continue
            path = os.path.join(dirpath, name)
            relative = os.path.relpath(path, root).replace('\\', '/')
            digest.update(relative.encode('utf-8') + b'\0')
            with open(path, 'rb') as source:
                digest.update(hashlib.sha256(source.read()).digest())
    return digest.hexdigest()


def evict_capability_modules() -> int:
    """在宿主进程内剔除第一方模块，下次 import 时全新加载。

    返回剔除的模块数。调用方负责在剔除后不要继续使用已持有的旧引用。
    """
    stale = [
        name for name in list(sys.modules)
        if name.startswith(_RELOAD_PREFIX)
        # 本模块自身留下：它正在执行，剔除它没有意义
        and name != __name__
    ]
    for name in stale:
        module = sys.modules.pop(name, None)
        cached = getattr(module, '__cached__', None)
        if cached and os.path.isfile(cached):
            os.remove(cached)
        parent_name, _, child = name.rpartition('.')
        parent = sys.modules.get(parent_name)
        if parent is not None and getattr(parent, child, None) is module:
            delattr(parent, child)
    importlib.invalidate_caches()
    return len(stale)
