"""Cooperative cancellation for long-running analysis.

The 2026-07-28 stdio binding says a server SHOULD stop work on a cancelled
request as soon as practical. codeTree cannot do that pre-emptively: its
tools are sync functions running in a worker thread, Python has no way to
interrupt a running thread, and FastMCP's concrete request context does not
expose the SDK's `cancel_requested` event. The SDK's scope cancellation
therefore abandons the *answer* while the work carries on. Measured on
FastMCP 4.0.0b5: a 6 s tool ran the full 6 s after the client cancelled at
0.5 s.

So the analysis has to ask. `server.py` watches `notifications/cancelled`
and records the request id here; the slow loops in `indexer.py` and
`graph/queries.py` take a `should_stop` predicate and raise `CancelledWork`
when it fires. This module holds the pieces both sides need, since
`server.py` imports `indexer.py` and the dependency cannot run the other
way.
"""

import threading


class CancelledWork(Exception):
    """Raised inside a long analysis when its request has been cancelled.

    Caught by the tool wrapper in `server.py`. The client is never told:
    a cancelled request is never answered.
    """


class CancelRegistry:
    """Request ids the client has cancelled.

    Ids must be correlated, not merely counted: a sessionless client can
    have several calls in flight, and a bare "something was cancelled" flag
    would abort work nobody cancelled.

    Kept in a bounded FIFO. Ids only grow within a process and a cancelled
    request is never answered, so forgetting an old one costs nothing.

    Ids are normalised to `str`. The two sides disagree on type: the
    cancelled notification carries `requestId` as an int while
    `Context.request_id` is the same value as a string, so comparing them
    raw silently matches nothing and the whole mechanism becomes dead code.
    """

    def __init__(self, limit: int = 256):
        self._limit = limit
        self._ids: list = []
        self._lock = threading.Lock()

    def cancel(self, request_id) -> None:
        request_id = str(request_id)
        with self._lock:
            if request_id in self._ids:
                return
            self._ids.append(request_id)
            if len(self._ids) > self._limit:
                del self._ids[: len(self._ids) - self._limit]

    def is_cancelled(self, request_id) -> bool:
        request_id = str(request_id)
        with self._lock:
            return request_id in self._ids

    def clear(self) -> None:
        with self._lock:
            self._ids.clear()


CANCELLED_REQUESTS = CancelRegistry()
