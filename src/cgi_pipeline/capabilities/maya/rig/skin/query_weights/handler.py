"""Read-only native array skin weight inspection, including full-model artifacts."""
import time
from ..core import _receipt
from ..weights import read


def execute(params, context):
    return _receipt(context, "maya.rig.skin.query_weights", time.perf_counter(), params,
                    lambda: read(params, context))
