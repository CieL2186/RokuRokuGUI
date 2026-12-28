"""Drive the real USI state machine with a controllable clock and a recorded pipe."""

from dataclasses import replace
from unittest.mock import Mock, patch

from source.core.position import Position
from source.engine.ai_worker import AIWorker, EngineState
from source.engine.match_transport import MatchTransport
from source.engine.search_info import SearchContext, SearchEngine, SearchMailbox, SearchPosition
from source.engine.usi_parser import USIIdentity
from source.engine.usi_transport import State


def with_mailbox(search, generation=1):
    context = SearchContext(search.request.search_id, SearchEngine(generation, USIIdentity()),
                            SearchPosition.capture(Position()), 0)
    return replace(search, info_mailbox=SearchMailbox(context))


class ControlledEngine:
    def __init__(self, clock, **kwargs):
        self.clock = clock
        self.worker = AIWorker("black", "fixture", **kwargs)
        with patch.object(MatchTransport, "start"):
            self.worker.start_match(1)
        self.worker._poll_timer.stop()
        self.worker.state = EngineState.READY
        self.transport = self.worker._transport
        self.transport._state = State.READY
        self.sent = []
        self.write = Mock(return_value=True)
        self.kill = Mock()
        self.transport._send = self._send

    def _send(self, stream, command):
        self.sent.append(command)
        if not self.write(command):
            raise BrokenPipeError(command)

    def drain(self):
        get = self.transport._writes.get
        with patch.object(self.transport._writes, "get",
                          lambda: None if self.transport._writes.empty() else get(block=False)):
            self.transport._write(None)
        if self.transport._kill and not self.kill.called:
            self.kill()
        self.worker._poll_transport()

    def search(self, request):
        self.worker.search(with_mailbox(request))
        self.drain()

    def receive(self, line):
        self.transport._receive(line, self.clock(), self.clock())
        self.drain()

    def tick(self):
        if self.transport._check_deadline() and not self.transport._kill:
            self.transport._kill = True
            self.kill()
        self.drain()

    def shutdown(self, result):
        self.worker.shutdown(result)
        self.drain()

    def finish(self, code=0):
        with self.transport._changed:
            if self.transport.state is not State.FINISHED:
                self.transport._finish(code)
        self.worker._poll_transport()
