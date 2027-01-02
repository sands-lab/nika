"""Observe a timeline while its benchmark engine owns execution and recovery."""

from nika.benchmark_engine.client import EngineClient
from nika.execution.schedule_owner import (
    register_runner,
    release_runner,
    write_schedule_owner,
)
from nika.remote.schedule import RemoteSessionScheduler


class EngineSessionScheduler(RemoteSessionScheduler):
    """The frontend's view of a timeline; the engine holds its schedule."""

    def __init__(self, engine, handle):
        super().__init__(
            handle.session_id, None, client=engine, session_dir=handle.trial_path
        )
        self.handle = handle

    def _call(self, operation, **kwargs):
        return self.client.schedule_operation(self.handle, operation)

    def _sync(self):
        # Engine containers and the frontend share trial artifacts and SessionStore.
        pass

    def prepare(self):
        # begin() already prepared the timeline on the engine. Native engines
        # register their actual scheduler when it starts; container engines
        # need this observer for the frontend's agent continuation loop.
        write_schedule_owner(self.directory, self.session_id)
        if isinstance(self.client, EngineClient):
            register_runner(self.session_id, lambda: self)
        self._prepared = True

    def wait_agent_start(self):
        self._call("agent-ready")

    def close(self):
        """Stop observing. ``stop_trial`` closes the timeline on the engine.

        The engine reads the fault's presence there before it recovers the
        timeline's failures, and skips the reads for an aborted trial.
        """
        if self._closed:
            return
        self._closed = True
        release_runner(self.session_id, self)
