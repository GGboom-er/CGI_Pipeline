"""Filename-boundary tests; native Maya path acceptance is tested separately."""
import os
from types import SimpleNamespace

import pytest

from cgi_pipeline.core import abc_reader


def configure(monkeypatch, *, windows=True, code_page=936):
    monkeypatch.setattr(abc_reader, 'os', SimpleNamespace(
        name='nt' if windows else 'posix', fspath=os.fspath, path=os.path))
    monkeypatch.setattr(abc_reader, 'ctypes', SimpleNamespace(
        windll=SimpleNamespace(kernel32=SimpleNamespace(GetACP=lambda: code_page))))
    opened = []
    monkeypatch.setattr(abc_reader, 'IArchive', lambda value: opened.append(value) or 'archive')
    return opened


def test_ascii_filename_keeps_original_native_argument(monkeypatch, tmp_path):
    path = tmp_path/'ascii archive.abc'
    opened = configure(monkeypatch)
    assert abc_reader._open_archive(str(path)) == 'archive'
    assert opened == [str(path)]


def test_existing_chinese_filename_uses_exact_system_acp_bytes_without_file_changes(monkeypatch, tmp_path):
    path = tmp_path/'中文 archive.abc'; path.write_bytes(b'exact original bytes')
    before = list(tmp_path.iterdir())
    opened = configure(monkeypatch)
    assert abc_reader._open_archive(str(path)) == 'archive'
    assert opened == [str(path).encode('cp936')]
    assert opened[0].decode('cp936') == str(path)
    assert path.read_bytes() == b'exact original bytes' and list(tmp_path.iterdir()) == before


def test_missing_unicode_filename_is_not_encoded_or_opened(monkeypatch, tmp_path):
    path = tmp_path/'不存在.abc'; opened = configure(monkeypatch)
    with pytest.raises(FileNotFoundError): abc_reader._open_archive(str(path))
    assert opened == [] and list(tmp_path.iterdir()) == []


def test_unrepresentable_filename_fails_without_substitution_or_new_copy(monkeypatch, tmp_path):
    path = tmp_path/'emoji_😀.abc'; path.write_bytes(b'original')
    opened = configure(monkeypatch)
    with pytest.raises(ValueError, match='system ACP 936'):
        abc_reader._open_archive(str(path))
    assert opened == [] and list(tmp_path.iterdir()) == [path]
    assert path.read_bytes() == b'original'


def test_utf8_system_acp_is_obtained_from_windows_not_locale(monkeypatch, tmp_path):
    path = tmp_path/'中文😀.abc'; path.write_bytes(b'original')
    opened = configure(monkeypatch, code_page=65001)
    abc_reader._open_archive(str(path))
    assert opened == [str(path).encode('utf8')]


def test_nonwindows_unicode_filename_preserves_native_string(monkeypatch, tmp_path):
    path = str(tmp_path/'中文.abc'); opened = configure(monkeypatch, windows=False)
    abc_reader._open_archive(path)
    assert opened == [path]


def test_native_open_error_does_not_retry_different_filenames(monkeypatch, tmp_path):
    path = tmp_path/'中文.abc'; path.write_bytes(b'original')
    opened = configure(monkeypatch)
    def reject(value):
        opened.append(value)
        raise RuntimeError('Unknown core type')
    monkeypatch.setattr(abc_reader, 'IArchive', reject)
    with pytest.raises(RuntimeError, match='Unknown core type'):
        abc_reader._open_archive(str(path))
    assert opened == [str(path).encode('cp936')]
