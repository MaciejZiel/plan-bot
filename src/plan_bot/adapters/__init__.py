"""Chat platform adapters. Each one only translates platform events to the shared router."""

from __future__ import annotations

import aiohttp

#: Cap on opening a connection (DNS, TCP, TLS) to a chat platform. Kept separate from the
#: total timeout: a request that never left this machine can be retried without risk.
CONNECT_SECONDS = 10.0


def may_have_arrived(exc: BaseException) -> bool:
    """Whether a failed request may still have reached the platform.

    True for a timeout once the connection stood (the request may have been read and
    acted on); false for a timeout while connecting, when nothing was sent.
    """
    return isinstance(exc, TimeoutError) and not isinstance(exc, aiohttp.ConnectionTimeoutError)
