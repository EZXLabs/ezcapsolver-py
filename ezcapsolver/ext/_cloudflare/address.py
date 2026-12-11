"""Addresses a Cloudflare run requests or reports.

The rules follow the reference flow (``cf-demo/CloudFlare.py``): a page address
gets ``/`` as its path when it has none, its origin is serialised the way a
browser does, and a standalone Turnstile page is addressed by the service's path
version, a random segment and the widget's site key.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Self
from urllib.parse import urlsplit

from .._errors import CloudflareError

#: Origin standalone Turnstile pages, and the flows of every Turnstile, live on.
CHALLENGES_ORIGIN = "https://challenges.cloudflare.com"
#: Characters the random segment of a Turnstile page address is drawn from.
SEGMENT_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
#: Length of the random segment of a Turnstile page address.
SEGMENT_LENGTH = 5

# Default port of each scheme a page address may use; an origin leaves it out.
_DEFAULT_PORTS = {"http": 80, "https": 443}
# Characters that cannot stand in a host once it is IDNA-encoded.
_HOST_FORBIDDEN = "\\%#/?"


@dataclass(frozen=True, slots=True)
class SiteAddress:
    """A page address on the protected site, checked once and read several ways.

    Attributes:
        website_url: The address as sent in ``websiteURL``, with ``/`` as its
            path when it had none.
        origin: ``scheme://host[:port]``: the host IDNA-encoded, an IPv6 host in
            brackets, and the scheme's default port left out.
    """

    website_url: str
    origin: str

    @classmethod
    def parse(cls, raw: str, field: str) -> Self:
        """Check an http(s) address, naming ``field`` in the error."""
        website_url = with_path(raw)
        try:
            parts = urlsplit(website_url)
        except ValueError as error:
            # A malformed bracketed host, or a host NFKC would turn into a separator.
            raise CloudflareError(f"{field} {raw!r} is not a valid URL: {error}") from None
        if parts.scheme not in _DEFAULT_PORTS or not parts.hostname:
            raise CloudflareError(f"{field} {raw!r} is not an http(s) URL")
        try:
            host = parts.hostname.encode("idna").decode("ascii")
            port = parts.port
        except (UnicodeError, ValueError) as error:
            raise CloudflareError(f"{field} {raw!r} is not a valid URL: {error}") from None
        if any(character.isspace() or character in _HOST_FORBIDDEN for character in host):
            raise CloudflareError(f"{field} {raw!r} has an invalid host")
        if ":" in host:
            host = f"[{host}]"
        suffix = f":{port}" if port is not None and port != _DEFAULT_PORTS[parts.scheme] else ""
        return cls(website_url, f"{parts.scheme}://{host}{suffix}")

    def submit_referer(self, challenge_token: str) -> str:
        """Return the referer of the final challenge submission (``send_hash``).

        It is the page address without its fragment, with the challenge token
        appended as a query parameter: joined with ``&`` when the address
        already holds a ``=``, and with ``?`` otherwise.
        """
        page = urlsplit(self.website_url)._replace(fragment="").geturl()
        return f"{page}{'&' if '=' in page else '?'}{challenge_token}"


def with_path(url: str) -> str:
    """Give an address ``/`` as its path when it has none (``fix_url_path``).

    ``https://example.com`` becomes ``https://example.com/``, and
    ``https://example.com?a=1`` becomes ``https://example.com/?a=1``.
    """
    scheme_end = url.find("://")
    if scheme_end < 0:
        return url
    authority_start = scheme_end + 3
    authority_end = min(
        (
            position
            for separator in "/?#"
            if (position := url.find(separator, authority_start)) >= 0
        ),
        default=len(url),
    )
    if authority_end > authority_start and url[authority_end : authority_end + 1] != "/":
        return f"{url[:authority_end]}/{url[authority_end:]}"
    return url


def turnstile_page_url(now_version: str, segment: str, site_key: str) -> str:
    """Return the address of a standalone Turnstile page for one widget."""
    return (
        f"{CHALLENGES_ORIGIN}/cdn-cgi/challenge-platform/h/{now_version}/turnstile/f/av0"
        f"/rch/{segment}/{site_key}/light/fbE/new/normal?lang=auto"
    )


def random_segment() -> str:
    """Return the per-load segment of a Turnstile page address: five of ``[a-z0-9]``."""
    return "".join(random.choices(SEGMENT_ALPHABET, k=SEGMENT_LENGTH))
