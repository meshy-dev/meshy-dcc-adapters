"""Let the test's main thread pump the standalone servers it starts.

In mayapy, ``MayaMcpServer`` queues scene calls for the main thread
(``MayaStandaloneDispatcher``).  The HTTP helpers in ``_support`` pump every
running server's dispatcher while they wait for a reply.
"""

from __future__ import annotations

import pytest


@pytest.fixture(scope="session", autouse=True)
def standalone_host_loops():
    # Imported here: ``_support`` skips the module when mayapy is missing.
    from meshy_dcc_maya.dispatcher import MayaStandaloneDispatcher
    from meshy_dcc_maya.server import MayaMcpServer

    from ._support import _ACTIVE_DISPATCHERS

    start = MayaMcpServer.start
    stop = MayaMcpServer.stop

    def tracked_start(server, *args, **kwargs):
        handle = start(server, *args, **kwargs)
        if isinstance(server._maya_dispatcher, MayaStandaloneDispatcher):
            _ACTIVE_DISPATCHERS[id(server)] = server._maya_dispatcher
        return handle

    def tracked_stop(server, *args, **kwargs):
        try:
            return stop(server, *args, **kwargs)
        finally:
            _ACTIVE_DISPATCHERS.pop(id(server), None)

    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(MayaMcpServer, "start", tracked_start)
        patcher.setattr(MayaMcpServer, "stop", tracked_stop)
        yield
    _ACTIVE_DISPATCHERS.clear()
