"""Opening the browser session of a DataDome run, and sending its requests.

This is the only module of the package that imports ``lkrequest`` at run time.
"""

from __future__ import annotations

import re

import lkrequest

from ...errors import _PROXY_HINT
from .._errors import BrowserRequestError, DataDomeError
from .headers import BrowserProfile, Headers

#: Seconds each browser-side request may take.
BROWSER_REQUEST_TIMEOUT = 30.0


def open_session(profile: BrowserProfile, proxy: str | None) -> lkrequest.Session:
    """Open the cookie-keeping session with the Chrome fingerprint of the profile."""
    preset = getattr(lkrequest.Client, f"chrome_{profile.chrome_major}", None)
    if preset is None:
        raise DataDomeError(
            f"no TLS fingerprint for Chrome {profile.chrome_major}; use 131, or 144 to 159"
        )
    if proxy is not None and _credentials_cut_short(proxy):
        raise DataDomeError(f"the proxy is not usable; {_PROXY_HINT}")
    client: lkrequest.Client = preset()
    try:
        return client.session(proxy=proxy)
    except ValueError:
        # The lkrequest message quotes the whole proxy URL, password included, so it goes
        # neither into the message nor into the traceback.
        raise DataDomeError(f"the proxy is not usable; {_PROXY_HINT}") from None


def _credentials_cut_short(proxy: str) -> bool:
    """Tell whether an unescaped character in the credentials ended the host part early.

    lkrequest then takes the username for the host and the digits the password starts
    with for the port, and names both when the connection fails.
    """
    scheme, _, rest = proxy.partition(":")
    if scheme.lower() in ("http", "https"):
        rest = rest.replace("\\", "/")  # lkrequest reads a \ in an http URL as a /.
    # The host part ends at the first /, ? or #. An @ after that is the one that should
    # have ended the credentials.
    return re.search(r"[/?#].*@", rest.lstrip("/"), re.DOTALL) is not None


class BrowserSession:
    """Browser side of a challenge run: one session and the identity it presents.

    Attributes:
        profile: The browser identity every request presents.
    """

    __slots__ = ("_session", "profile")

    def __init__(self, session: lkrequest.Session, profile: BrowserProfile) -> None:
        """Wrap an open session."""
        self._session = session
        self.profile = profile

    async def get(self, url: str, headers: Headers) -> str:
        """Send a GET and return the response body.

        The status is not checked: DataDome answers an intercepted page with an
        error status, and the body is what tells the cases apart.
        """
        try:
            response = await self._session.get(
                url, headers=headers, timeout=BROWSER_REQUEST_TIMEOUT
            )
        except lkrequest.RequestError as error:
            raise BrowserRequestError(f"GET {url} failed: {error}") from error
        return _body(response)

    async def post(self, url: str, headers: Headers, body: str) -> str:
        """Send a form POST and return the response body."""
        try:
            response = await self._session.post(
                url, headers=headers, body=body.encode("utf-8"), timeout=BROWSER_REQUEST_TIMEOUT
            )
        except lkrequest.RequestError as error:
            raise BrowserRequestError(f"POST {url} failed: {error}") from error
        return _body(response)


def _body(response: lkrequest.Response) -> str:
    """Decode a response body leniently."""
    return response.content.decode("utf-8", errors="replace")
