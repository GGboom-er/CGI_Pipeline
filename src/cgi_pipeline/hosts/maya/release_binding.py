"""Bind CGI's Python dispatch to the selected release without reopening Maya.

Only first-party CGI modules are replaced, before the API handler runs and under
the existing per-port/main-thread dispatch boundary. Native Maya and scene state
are never unloaded. Failed binding restores the previous Python ownership.
"""
from __future__ import annotations
import importlib
import os
from pathlib import Path
import sys

def bind_release(source_root, data_root, implementation_version, catalog_version):
    source=Path(source_root).resolve();data=Path(data_root).resolve()
    package=source/'cgi_pipeline'
    if not source.is_dir() or not (package/'__init__.py').is_file() or not data.is_dir():
        raise RuntimeError('FOREGROUND_RELEASE_INVALID: source/data root is unavailable')
    if not implementation_version or not catalog_version:
        raise RuntimeError('FOREGROUND_RELEASE_INVALID: explicit implementation/catalog versions required')
    previous={n:m for n,m in sys.modules.items() if n=='cgi_pipeline' or n.startswith('cgi_pipeline.')}
    changed=any(getattr(m,'__file__',None) and not Path(m.__file__).resolve().is_relative_to(package)
                for m in previous.values())
    old_path=list(sys.path);old_data=os.environ.get('CGI_DATA_ROOT');old_write=sys.dont_write_bytecode
    try:
        sys.dont_write_bytecode=True
        os.environ['CGI_DATA_ROOT']=str(data)
        sys.path[:]=[str(source)]+[p for p in sys.path if p!=str(source)]
        if changed:
            for name in previous:sys.modules.pop(name,None)
            importlib.invalidate_caches()
        from cgi_pipeline import catalog,paths
        from cgi_pipeline.core import runtime_version
        if paths.SOURCE_ROOT.resolve()!=source or paths.REPOSITORY_ROOT.resolve()!=data:
            raise RuntimeError('FOREGROUND_RELEASE_ROOT_MISMATCH')
        if runtime_version.LOADED_VERSION!=implementation_version or runtime_version.installed_version()!=implementation_version:
            raise RuntimeError('FOREGROUND_RELEASE_VERSION_MISMATCH')
        if catalog.snapshot()[1]!=catalog_version:
            raise RuntimeError('FOREGROUND_RELEASE_CATALOG_MISMATCH')
        receipt={'source_root':str(source),'data_root':str(data),'implementation_version':implementation_version,
                 'catalog_version':catalog_version,'rebound':changed,'evicted':sorted(previous) if changed else []}
        sys._cgi_foreground_release=receipt
        return receipt
    except Exception:
        for name in list(sys.modules):
            if name=='cgi_pipeline' or name.startswith('cgi_pipeline.'):sys.modules.pop(name,None)
        sys.modules.update(previous)
        sys.path[:]=old_path
        if old_data is None:os.environ.pop('CGI_DATA_ROOT',None)
        else:os.environ['CGI_DATA_ROOT']=old_data
        sys.dont_write_bytecode=old_write
        raise
