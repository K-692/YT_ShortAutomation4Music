"""Stop the app when the dashboard is closed.

Every open dashboard page sends a heartbeat every couple of seconds and a
"bye" when it is closed or navigated away. The app shuts itself down once a
dashboard was seen and no page has been alive for a short grace period (so a
reload doesn't count). Pages hidden in a background tab are throttled by the
browser, so they get a much longer allowance. The shutdown cancels any run.
"""
from __future__ import annotations

import time


class TabWatch:
    def __init__(self, grace_seconds: float = 8.0, hidden_seconds: float = 180.0, clock=time.monotonic):
        self.grace = grace_seconds
        self.hidden = hidden_seconds
        self._clock = clock
        self._alive: dict[str, float] = {}   # client id -> time it is considered gone
        self._empty_since: float | None = None
        self.seen = False                    # a dashboard has connected at least once

    def beat(self, client: str, hidden: bool = False) -> None:
        self.seen = True
        self._alive[client] = self._clock() + (self.hidden if hidden else self.grace)
        self._empty_since = None

    def bye(self, client: str) -> None:
        """The page told us it is closing (or reloading): count it gone after the normal grace."""
        if self._alive.pop(client, None) is not None and not self._alive:
            self._empty_since = self._clock()

    def _prune(self) -> None:
        now = self._clock()
        for c, t in [(c, t) for c, t in self._alive.items() if t <= now]:
            del self._alive[c]
            if not self._alive:
                self._empty_since = t        # the moment the last page was considered gone

    def should_stop(self) -> bool:
        self._prune()
        return self.seen and not self._alive and self._empty_since is not None \
            and self._clock() - self._empty_since >= 2.0
