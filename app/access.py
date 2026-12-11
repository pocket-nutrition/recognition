"""Who may use this server, and the bounded check that tells a phone before it records.

A drop-token capture is accepted for an account on the allow-list (`allowed_accounts`) or the demo list.
Any other account follows `default_pool`: with `open` (the default) it goes to the real worker as if it
were on the allow-list; with `closed` it is refused at `POST /captures` with `ACCOUNT_NOT_ALLOWED` and
nothing is queued; with `demo` it joins the demo pool.
`GET /access` lets the phone ask the same question first. It answers only for the account the drop token
belongs to (so it cannot be used to probe other accounts), says nothing about workers, and is rate
limited because each check asks a vault.
"""

import time

from fastapi import HTTPException
from fastapi.responses import JSONResponse

# Stable machine-readable code of the refusal. Apps match on (403, this code), never on the text.
ACCOUNT_NOT_ALLOWED = "account_not_allowed"
NOT_ALLOWED_STATUS = 403


def not_allowed_response() -> JSONResponse:
    return JSONResponse(
        status_code=NOT_ALLOWED_STATUS,
        content={"detail": "recognition is not open to this account", "code": ACCOUNT_NOT_ALLOWED},
    )


class WindowLimiter:
    """At most `limit` calls per `window_s` seconds, for the whole service (fixed window, in memory)."""

    def __init__(self, limit: int, window_s: float, clock=time.monotonic):
        self._limit = limit
        self._window_s = window_s
        self._clock = clock
        self._start = clock()
        self._count = 0

    def take(self) -> None:
        """Counts one call, or raises 429 with `Retry-After` when the window is used up."""
        now = self._clock()
        if now - self._start >= self._window_s:
            self._start, self._count = now, 0
        if self._count >= self._limit:
            retry = max(1, int(self._start + self._window_s - now + 0.999))
            raise HTTPException(status_code=429, detail="too many checks, retry later", headers={"Retry-After": str(retry)})
        self._count += 1
