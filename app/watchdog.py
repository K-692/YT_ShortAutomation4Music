"""Stop the app when the dashboard tab is closed.

The dashboard keeps one Server-Sent-Events connection open. When the last one
drops and stays gone for a grace period (so a page reload doesn't count), the
app shuts itself down; the shutdown cancels any run in progress.
"""
from __future__ import annotations

import time


class TabWatch:
    def __init__(self, grace_seconds: float = 12.0, clock=time.monotonic):
        self.grace = grace_seconds
        self._clock = clock
        self.connections = 0
        self.seen = False          # a dashboard has connected at least once
        self._empty_since: float | None = None

    def opened(self) -> None:
        self.connections += 1
        self.seen = True
        self._empty_since = None

    def closed(self) -> None:
        self.connections = max(0, self.connections - 1)
        if self.connections == 0:
            self._empty_since = self._clock()

    def should_stop(self) -> bool:
        """True once a dashboard was open and every tab has been gone for the grace period."""
        return (self.seen and self.connections == 0 and self._empty_since is not None
                and self._clock() - self._empty_since >= self.grace)
