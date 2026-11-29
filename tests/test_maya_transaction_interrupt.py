"""Cancellation must restore owned work without consuming prior user history."""
from copy import deepcopy

import pytest

from cgi_pipeline.capabilities.maya import animation_core, scene_transaction


class History:
    def __init__(self):
        self.value = 7
        self.queue = [("user_edit", 0)]
        self.open = None

    def undoInfo(self, **flags):
        if flags.get("query"):
            if flags.get("state"):
                return True
            if flags.get("undoQueueEmpty"):
                return not self.queue
            if flags.get("undoName"):
                return self.queue[-1][0] if self.queue else ""
        if flags.get("openChunk"):
            self.open = (flags["chunkName"], deepcopy(self.value))
        if flags.get("closeChunk"):
            name, before = self.open
            if before != self.value:
                self.queue.append((name, before))
            self.open = None

    def undo(self):
        _, self.value = self.queue.pop()


@pytest.mark.parametrize("mutate", [scene_transaction.mutate, animation_core._mutate])
@pytest.mark.parametrize("exception", [RuntimeError, KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("writes", [False, True])
def test_failure_restores_only_this_request(mutate, exception, writes):
    host = History()

    def operation():
        if writes:
            host.value = 19
        raise exception("cancelled")

    with pytest.raises(exception, match="cancelled"):
        mutate(host, "operation", operation)
    assert host.value == 7
    assert host.queue == [("user_edit", 0)]
    assert host.open is None


def test_cancel_during_readback_restores_written_values():
    host = History()

    def verify(_result):
        raise KeyboardInterrupt("cancelled while verifying")

    with pytest.raises(KeyboardInterrupt):
        scene_transaction.mutate(host, "operation", lambda: setattr(host, "value", 19), verify)
    assert host.value == 7 and host.open is None
    assert host.queue == [("user_edit", 0)]
