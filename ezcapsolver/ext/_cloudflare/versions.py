"""The browser of step 1 and the Turnstile version of step 10, asked for once.

Every step is billed, and both answers hold until the service retires them, so
the client keeps them and asks again only when a step reports one retired.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from .models import CloudflareBrowser


class Cached[T]:
    """One answer of the service: fetched on first use, kept until a step reports it retired."""

    __slots__ = ("_lock", "_value")

    def __init__(self) -> None:
        """Start empty; the first caller fetches."""
        self._lock = asyncio.Lock()
        self._value: T | None = None

    async def get(self, fetch: Callable[[], Awaitable[T]]) -> T:
        """Return the kept answer, or the one ``fetch`` returns when there is none.

        The lock is held while ``fetch`` runs, so callers arriving meanwhile wait
        for its answer instead of paying for one of their own. A failed fetch
        keeps nothing, and the next caller fetches again.
        """
        async with self._lock:
            if self._value is None:
                self._value = await fetch()
            return self._value

    async def replace(self, retired: T, fetch: Callable[[], Awaitable[T]]) -> T:
        """Return an answer to use instead of ``retired``, which a step reported unsupported.

        ``fetch`` runs only while ``retired`` is still the kept answer: callers
        that ran into it together pay for one replacement, and those after the
        first get the replacement it fetched.
        """
        async with self._lock:
            if self._value is not None and self._value is not retired:
                return self._value
            # Dropped first, so a failed fetch leaves the next caller to fetch
            # again instead of reusing what the service retired.
            self._value = None
            self._value = await fetch()
            return self._value


class CloudflareVersions:
    """What steps 1 and 10 named, kept for the life of one client.

    Attributes:
        browser: The browser to present, from step 1.
        turnstile_version: The Turnstile version (``now_version``) standalone
            widgets load, from step 10.
    """

    __slots__ = ("browser", "turnstile_version")

    def __init__(self) -> None:
        """Start with nothing asked yet."""
        self.browser: Cached[CloudflareBrowser] = Cached()
        self.turnstile_version: Cached[str] = Cached()
