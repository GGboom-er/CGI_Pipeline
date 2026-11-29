"""Managed array artifacts shared by geometry and skin APIs, never arbitrary code."""
from pathlib import Path
import math
import sys
from zipfile import ZipFile

from cgi_pipeline.paths import REPOSITORY_ROOT
from cgi_pipeline.core.path_guard import is_protected_path


def array_path(value, *, write=False):
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("Array artifact paths must be absolute")
    path = path.resolve()
    if is_protected_path(str(path)) or not any(
            path.is_relative_to(REPOSITORY_ROOT / name) for name in ("projects", "runs")):
        raise ValueError("Array artifacts must stay inside managed projects/runs")
    if path.suffix.lower() != ".npz":
        raise ValueError("Array artifacts must use .npz")
    if write:
        if path.exists():
            raise FileExistsError(f"Refusing to overwrite an array artifact: {path}")
        path.parent.mkdir(parents=True, exist_ok=True)
    elif not path.is_file():
        raise FileNotFoundError(str(path))
    return path


def save_arrays(path, data):
    import numpy as np
    path = array_path(path, write=True)
    # Exclusive open preserves the no-overwrite contract through the write itself.
    with path.open("xb") as stream:
        np.savez_compressed(stream, **data)
    return str(path)


def load_arrays(path, *, required_keys=(), allowed_keys=None, validate_headers=None):
    """Preflight selected NPY members before materializing any ndarray.

    Consumers declare the arrays they use. Other members remain compressed;
    full geometry/skin data is not silently truncated or capped by vertex count.
    The NPY header must describe exactly the ZIP member's uncompressed payload,
    so a tiny corrupt member cannot request an unrelated large allocation.
    """
    import numpy as np
    required = set(required_keys)
    allowed = None if allowed_keys is None else set(allowed_keys)
    if allowed is not None and not required <= allowed:
        raise ValueError("Required array keys must belong to allowed_keys")
    with array_path(path).open("rb") as stream:
        with ZipFile(stream) as archive:
            members = {}
            for member in archive.infolist():
                name = member.filename
                if (not name.endswith('.npy') or '/' in name or '\\' in name
                        or name[:-4] in ('', '.', '..') or name in members):
                    raise ValueError("NPZ must contain unique, flat NPY members")
                members[name] = member
            keys = {name[:-4] for name in members}
            if not required <= keys:
                raise ValueError("Missing array fields: " + ', '.join(sorted(required - keys)))
            selected = sorted(keys if allowed is None else keys & allowed)
            headers = {}
            for key in selected:
                member = members[key + '.npy']
                with archive.open(member) as value:
                    version = np.lib.format.read_magic(value)
                    readers = {(1, 0): np.lib.format.read_array_header_1_0,
                               (2, 0): np.lib.format.read_array_header_2_0}
                    if version not in readers:
                        raise ValueError("Only NPY v1/v2 arrays are supported")
                    shape, fortran_order, dtype = readers[version](value)
                    if (dtype.hasobject or dtype.fields is not None
                            or dtype.kind not in 'biufcUS' or dtype.itemsize <= 0):
                        raise ValueError("Array artifact dtype must be a plain non-object scalar")
                    if any(type(n) is not int or n < 0 for n in shape):
                        raise ValueError("Array artifact dimensions must be nonnegative integers")
                    size = math.prod(shape) * dtype.itemsize
                    if size > sys.maxsize or value.tell() + size != member.file_size:
                        raise ValueError("NPY header shape/dtype does not match its payload size")
                    # ZIP's uncompressed-size field is also caller-controlled.
                    # Stream selected bytes once without retaining them, validating
                    # actual expansion/CRC before NumPy can allocate from the header.
                    actual_size = 0
                    while chunk := value.read(1024 * 1024):
                        actual_size += len(chunk)
                    if actual_size != size:
                        raise ValueError("NPY payload is shorter than its declared shape")
                    headers[key] = {'shape': shape, 'dtype': dtype,
                                    'fortran_order': fortran_order}
            if validate_headers is not None:
                validate_headers(headers)
        stream.seek(0)
        with np.load(stream, allow_pickle=False) as data:
            # NpzFile already returns an owned ndarray; copying doubled peak memory.
            return {key: data[key] for key in selected}
