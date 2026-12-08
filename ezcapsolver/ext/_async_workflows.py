"""Workflow methods of the async client."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .._base import BaseClient
from ..errors import EzCaptchaError

if TYPE_CHECKING:
    from ..responses import Solved
    from ..tasks import Task
    from ._cloudflare import (
        CloudflareChallenge,
        CloudflareClearance,
        CloudflareTurnstile,
        CloudflareTurnstileToken,
    )
    from ._cloudflare.versions import CloudflareVersions
    from ._datadome import DataDomeChallenge, DataDomeCookie

#: The extra that installs what the DataDome workflow needs.
_DATADOME_EXTRA = "ezcapsolver-py[dd]"
#: The extra that installs what the Cloudflare workflows need.
_CLOUDFLARE_EXTRA = "ezcapsolver-py[cf]"
#: The modules of that extra the Cloudflare workflows import.
_CLOUDFLARE_MODULES = frozenset({"json5", "lkrequest"})


class AsyncWorkflows(BaseClient):
    """One ``solve_*_workflow`` per extension; see :mod:`ezcapsolver.ext`."""

    __slots__ = ("_cloudflare_versions",)

    #: What the Cloudflare workflows asked the service for; set on first use.
    _cloudflare_versions: CloudflareVersions

    async def sync_solve[S](self, task: Task[S]) -> Solved[S]:
        """Run a task synchronously. Implemented by the concrete client."""
        raise NotImplementedError

    async def solve_data_dome_workflow(self, challenge: DataDomeChallenge) -> DataDomeCookie | None:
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
            from ._datadome.workflow import solve_data_dome
        except ModuleNotFoundError as error:
            if error.name != "lkrequest":
                raise
            raise EzCaptchaError(
                f"the DataDome workflow needs lkrequest; install {_DATADOME_EXTRA}"
            ) from error
        return await solve_data_dome(self, challenge)

    async def solve_cloudflare_challenge_workflow(
        self, challenge: CloudflareChallenge
    ) -> CloudflareClearance | None:
        """Clear the Cloudflare challenge in front of a page and return its cookies.

        Only the page address is needed; the whole flow runs inside this call:

        1. Step 1 names the browser to present: its headers go on every
           browser-side request, and its Chrome version picks the TLS
           fingerprint.
        2. The target page is fetched. A page without a 5-second or JSD
           challenge ends the run and returns ``None``.
        3. A 5-second challenge runs steps 2 to 9, fetching and posting what
           each step names, then submits the final form back to the page.
        4. A JSD or precursor challenge loads its script and runs step 11, then
           posts the submission it returns.

        Every step is a ``CloudFlareTaskProxyless`` task on the synchronous
        endpoint, so a run costs 7 or 8 tasks for a 5-second challenge (step 7
        runs only when Cloudflare asks for a click), or 1 for a JSD challenge.
        Step 1 is asked once per client and its browser kept for later runs. A
        step answering ``Cloudflare_UA_NOT_SUPPORTED`` means the service has
        retired that browser: step 1 is asked again and the run starts over
        once with the new one. Browser-side requests go through
        ``challenge.proxy``. Needs the ``cf`` extra.

        The cookies are tied to the browser in
        :attr:`~ezcapsolver.ext.CloudflareClearance.browser` and to the IP of
        the proxy: keep using both on the requests that carry them.

        Args:
            challenge: The page, and the proxy to reach it through.

        Returns:
            The cookies and the browser that cleared the challenge, or ``None``
            when the page carries no challenge.

        Raises:
            CloudflareError: The flow cannot go on: an unusable ``target_url``
                or ``proxy``, a browser step 1 returned without a TLS
                fingerprint, a page or a step answer missing what the next step
                needs, or a submission Cloudflare did not accept.
            CloudflareBrowserRequestError: A request to the protected site or to
                Cloudflare failed.
            EzCaptchaError: The ``cf`` extra is not installed, or an API call
                failed as it would from ``sync_solve``.
        """
        try:
            from ._cloudflare.workflow import solve_cloudflare_challenge
        except ModuleNotFoundError as error:
            _require_cloudflare_extra(error)
            raise
        return await solve_cloudflare_challenge(self, self._cloudflare_cache(), challenge)

    async def solve_cloudflare_turnstile_workflow(
        self, turnstile: CloudflareTurnstile
    ) -> CloudflareTurnstileToken:
        """Get a token for a standalone Cloudflare Turnstile widget.

        The whole flow runs inside this call: step 1 names the browser to
        present, step 10 the Turnstile version the widget's page address is
        built from, and steps 4 to 8 work through the widget, loading and
        posting what each one names. Step 8 returns the token.

        Every step is a ``CloudFlareTaskProxyless`` task on the synchronous
        endpoint, so a run costs 4 tasks, or 5 when Cloudflare asks for a
        click. Steps 1 and 10 are asked once per client and their answers kept
        for later runs. A step answering
        ``Cloudflare_TURNSTILE_VERSION_NOT_SUPPORTED`` means the service has
        retired that version: step 10 is asked again and steps 4 to 8 run once
        more on the new one. Browser-side requests go through
        ``turnstile.proxy``. Needs the ``cf`` extra.

        Submit the token with the headers of
        :attr:`~ezcapsolver.ext.CloudflareTurnstileToken.browser`.

        Args:
            turnstile: The widget, and the proxy to reach Cloudflare through.

        Returns:
            The token, and the browser it was produced for.

        Raises:
            CloudflareError: The flow cannot go on: an unusable ``website_url``
                or ``proxy``, a browser step 1 returned without a TLS
                fingerprint, or a step answer missing what the next step needs.
            CloudflareBrowserRequestError: A request to Cloudflare failed.
            EzCaptchaError: The ``cf`` extra is not installed, or an API call
                failed as it would from ``sync_solve``.
        """
        try:
            from ._cloudflare.workflow import solve_cloudflare_turnstile
        except ModuleNotFoundError as error:
            _require_cloudflare_extra(error)
            raise
        return await solve_cloudflare_turnstile(self, self._cloudflare_cache(), turnstile)

    def _cloudflare_cache(self) -> CloudflareVersions:
        """Return what the Cloudflare workflows asked the service for, created on first use.

        It lives on the client, so steps 1 and 10 are billed once per client
        rather than once per run.
        """
        try:
            return self._cloudflare_versions
        except AttributeError:
            from ._cloudflare.versions import CloudflareVersions

            self._cloudflare_versions = CloudflareVersions()
            return self._cloudflare_versions


def _require_cloudflare_extra(error: ModuleNotFoundError) -> None:
    """Turn a missing Cloudflare dependency into an error naming the extra.

    Any other missing module is left for the caller to re-raise.
    """
    if error.name in _CLOUDFLARE_MODULES:
        raise EzCaptchaError(
            f"the Cloudflare workflows need lkrequest and json5; install {_CLOUDFLARE_EXTRA}"
        ) from error
