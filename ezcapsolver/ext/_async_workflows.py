"""Workflow methods of the async client."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .._base import BaseClient
from ..errors import EzCaptchaError

if TYPE_CHECKING:
    import lkrequest

    from ..responses import Solved
    from ..tasks import Task
    from ._cloudflare import CloudflareBrowser, CloudflareClearance, CloudflareTurnstileToken
    from ._cloudflare.workflow import CloudflareVersions
    from ._datadome import DataDomeChallenge, DataDomeCookie

#: The extra that installs what the DataDome workflow needs.
_DATADOME_EXTRA = "ezcapsolver-py[dd]"
#: The modules of that extra the DataDome workflow imports.
_DATADOME_MODULES = frozenset({"lkrequest"})
#: What a caller without that extra is told.
_DATADOME_MISSING = f"the DataDome workflow needs lkrequest; install {_DATADOME_EXTRA}"
#: The extra that installs what the Cloudflare workflows need.
_CLOUDFLARE_EXTRA = "ezcapsolver-py[cf]"
#: The modules of that extra the Cloudflare workflows import.
_CLOUDFLARE_MODULES = frozenset({"json5", "lkrequest", "zstandard"})
#: What a caller without that extra is told.
_CLOUDFLARE_MISSING = (
    f"the Cloudflare workflows need lkrequest, json5 and zstandard; install {_CLOUDFLARE_EXTRA}"
)


class AsyncWorkflows(BaseClient):
    """The workflow methods of every extension; see :mod:`ezcapsolver.ext`."""

    __slots__ = ("_cloudflare_versions",)

    #: What the Cloudflare workflows asked the service for; set on first use.
    _cloudflare_versions: CloudflareVersions

    async def sync_solve[S](self, task: Task[S]) -> Solved[S]:
        """Run a task synchronously. Implemented by the concrete client."""
        raise NotImplementedError

    async def solve_data_dome_challenge(
        self, challenge: DataDomeChallenge
    ) -> DataDomeCookie | None:
        """Clear the DataDome challenge in front of a page and return its cookie.

        Only the page address and a browser identity are needed; the whole flow
        runs inside this call:

        1. Fetch the target page. A page DataDome did not intercept ends the run
           and returns ``None``.
        2. Step one finds the challenge address, and the challenge page is
           fetched.
        3. The challenge script is read from that page, or fetched from
           DataDome's CDN when the page links it.
        4. Step two asks whether the service already caches the script.
        5. Step three computes the answer, sending the whole script only when it
           is not cached.
        6. The answer is submitted after the delay it asks for, and the cookie
           in DataDome's response is returned.

        Steps one to three are ``DataDomeTaskProxyless`` tasks on the synchronous
        endpoint, so a challenged page costs three tasks. Browser-side requests
        go through ``challenge.proxy`` with the Chrome TLS fingerprint of
        ``challenge.user_agent``. Needs the ``dd`` extra.

        Args:
            challenge: The page, and the browser identity to clear it with.

        Returns:
            The cookie DataDome issued, or ``None`` when it let the page through.

        Raises:
            DataDomeBlockedError: DataDome banned the IP; retry through a
                different proxy.
            DataDomeError: The flow cannot go on: an unusable ``target_url``,
                ``user_agent`` or ``proxy``, a challenge without a script, or a
                submission DataDome did not accept.
            BrowserRequestError: A request to the protected site or to DataDome
                failed.
            EzCaptchaError: The ``dd`` extra is not installed, or an API call
                failed as it would from ``sync_solve``.
        """
        try:
            from ._datadome.workflow import solve_data_dome_challenge
        except ModuleNotFoundError as error:
            _raise_if_extra_missing(error, _DATADOME_MODULES, _DATADOME_MISSING)
            raise
        return await solve_data_dome_challenge(self, challenge)

    async def cloudflare_browser(self) -> CloudflareBrowser:
        """Return the browser the Cloudflare workflows present, asking step 1 the first time.

        Step 1 runs once per client; later calls return the same browser until a
        workflow reports it retired. Fetch the page with these headers, through
        a session whose TLS fingerprint is that of the same Chrome version.
        Needs the ``cf`` extra.

        Returns:
            The User-Agent and Client Hints to present.

        Raises:
            CloudflareError: Step 1 answered without a field of the browser; it
                is not kept, so the next call asks again.
            EzCaptchaError: The ``cf`` extra is not installed, or the API call
                failed as it would from ``sync_solve``.
        """
        try:
            from ._cloudflare.workflow import cloudflare_browser
        except ModuleNotFoundError as error:
            _raise_if_extra_missing(error, _CLOUDFLARE_MODULES, _CLOUDFLARE_MISSING)
            raise
        return await cloudflare_browser(self, self._cloudflare_cache())

    async def solve_cloudflare_challenge(
        self, session: lkrequest.Session, website_url: str, html: str
    ) -> CloudflareClearance | None:
        """Clear the Cloudflare challenge on a page you fetched, through your session.

        Prepare the session and the page first:

        1. :meth:`cloudflare_browser` names the browser to present.
        2. Open ``session`` from your own lkrequest client, with the TLS
           fingerprint of that browser's Chrome version, through your proxy and
           with redirects off (``allow_redirects=False``): the flows read some
           of them themselves.
        3. Fetch the page through ``session``, sending that browser's headers.

        A page without a challenge returns ``None`` at once. A challenge page
        runs steps 2 to 9, fetching and posting what each step names, then
        submits the final form back to the page; when the page answers that
        with a precursor challenge, the steps run once more on it. A JSD or
        precursor challenge loads its script, runs step 11 and posts what it
        returns. Every request goes through ``session``, which stays open, so
        the cookies Cloudflare issues land in it: keep using it for the site.

        Every step is a ``CloudFlareTaskProxyless`` task on the synchronous
        endpoint, so a run costs 7 or 8 tasks for a challenge page (step 7
        runs only when Cloudflare asks for a click), 4 when the page embeds no
        Turnstile, twice that for a precursor challenge, or 1 for a JSD
        challenge. Step 2 or 11 answering ``Cloudflare_UA_NOT_SUPPORTED`` means
        the service has retired the browser: step 1 is asked for a new one at
        once, the error is raised, and :meth:`cloudflare_browser` returns the
        new browser. Open a session for it, fetch the page again and call this
        again. Needs the ``cf`` extra.

        Args:
            session: The lkrequest session to send every request through.
            website_url: Address of the page.
            html: The page, as ``session`` fetched it.

        Returns:
            The cookies and the browser that cleared the challenge, or ``None``
            when the page carries no challenge.

        Raises:
            CloudflareError: The flow cannot go on: an unusable
                ``website_url``, a page or a step answer missing what the next
                step needs, a page or script redirect pointing off the site, or
                a submission Cloudflare did not accept.
            CloudflareBrowserRequestError: A request through ``session``
                failed.
            ApiError: A step failed, as with ``Cloudflare_UA_NOT_SUPPORTED``.
            EzCaptchaError: The ``cf`` extra is not installed, or an API call
                failed as it would from ``sync_solve``.
        """
        try:
            from ._cloudflare.workflow import solve_cloudflare_challenge
        except ModuleNotFoundError as error:
            _raise_if_extra_missing(error, _CLOUDFLARE_MODULES, _CLOUDFLARE_MISSING)
            raise
        return await solve_cloudflare_challenge(
            self, self._cloudflare_cache(), session, website_url, html
        )

    async def solve_cloudflare_turnstile_challenge(
        self,
        session: lkrequest.Session,
        website_url: str,
        website_key: str,
        *,
        action: str = "",
        cdata: str = "",
    ) -> CloudflareTurnstileToken:
        """Get the token of a standalone Cloudflare Turnstile challenge, through your session.

        Open ``session`` as for :meth:`solve_cloudflare_challenge`.
        Step 10 names the Turnstile version the widget's page address is built
        from, and steps 4 to 8 work through the widget, loading and posting
        what each one names through ``session``. Step 8 returns the token.

        Every step is a ``CloudFlareTaskProxyless`` task on the synchronous
        endpoint, so a run costs 4 tasks, or 5 when Cloudflare asks for a
        click. Steps 1 and 10 are asked once per client and their answers kept
        for later runs. Step 4 answering
        ``Cloudflare_TURNSTILE_VERSION_NOT_SUPPORTED`` means the service has
        retired that version: step 10 is asked for a new one at once and the
        error is raised; the next run loads the widget at the new version.
        Any other error, ``Cloudflare_UA_NOT_SUPPORTED`` included, is raised
        as it is. Needs the ``cf`` extra.

        Submit the token with the headers of
        :attr:`~ezcapsolver.ext.CloudflareTurnstileToken.browser`.

        Args:
            session: The lkrequest session to send every request through.
            website_url: Page the widget sits on.
            website_key: The widget's site key, its ``data-sitekey``.
            action: The widget's ``action``; empty when it sets none.
            cdata: The widget's ``cdata``; empty when it sets none.

        Returns:
            The token, and the browser it was produced for.

        Raises:
            CloudflareError: The flow cannot go on: a step answer missing what
                the next step needs.
            CloudflareBrowserRequestError: A request through ``session``
                failed.
            ApiError: A step failed, as with ``Cloudflare_UA_NOT_SUPPORTED``.
            EzCaptchaError: The ``cf`` extra is not installed, or an API call
                failed as it would from ``sync_solve``.
        """
        try:
            from ._cloudflare.workflow import solve_cloudflare_turnstile_challenge
        except ModuleNotFoundError as error:
            _raise_if_extra_missing(error, _CLOUDFLARE_MODULES, _CLOUDFLARE_MISSING)
            raise
        return await solve_cloudflare_turnstile_challenge(
            self,
            self._cloudflare_cache(),
            session,
            website_url,
            website_key,
            action=action,
            cdata=cdata,
        )

    def _cloudflare_cache(self) -> CloudflareVersions:
        """Return what the Cloudflare workflows asked the service for, created on first use.

        It lives on the client, so steps 1 and 10 are billed once per client
        rather than once per run. The workflow module is already loaded: every
        caller imports it first.
        """
        try:
            return self._cloudflare_versions
        except AttributeError:
            from ._cloudflare.workflow import CloudflareVersions

            self._cloudflare_versions = CloudflareVersions()
            return self._cloudflare_versions


def _raise_if_extra_missing(
    error: ModuleNotFoundError, modules: frozenset[str], message: str
) -> None:
    """Raise ``message`` as an EzCaptchaError when ``error`` is about a module of an extra.

    Any other missing module is left for the caller to re-raise.
    """
    if error.name in modules:
        raise EzCaptchaError(message) from error
