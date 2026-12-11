"""The Cloudflare challenge and Turnstile challenge workflows.

This is the only module that imports ``lkrequest``; it is imported on first use,
so ``import ezcapsolver`` works without the extra. Every step is a
``CloudFlareTaskProxyless`` task on the synchronous endpoint; between steps the
caller's session fetches what the last one named. The order and the parameters
follow the reference flow (``cf-demo/CloudFlare.py``).
"""

from __future__ import annotations

import asyncio
import base64
import logging
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlencode, urljoin

import lkrequest

from ...errors import ApiError, EzCaptchaError
from ...responses import Solved
from ...solutions import CloudflareSolution
from ...tasks import (
    CloudflareJsdPage,
    CloudflareMainBody,
    CloudflareStep,
    CloudflareTask,
    CloudflareTurnstileScript,
    Task,
)
from .._errors import CloudflareBrowserRequestError, CloudflareError
from .address import SiteAddress, random_segment, turnstile_page_url
from .browser import Headers, HeaderSets
from .models import CloudflareBrowser, CloudflareClearance, CloudflareTurnstileToken
from .page import PageKind, challenge_token, classify, parse_challenge_page, parse_jsd_params
from .versions import CloudflareVersions, Kept

logger = logging.getLogger("ezcapsolver")

#: Seconds each browser-side request may take.
BROWSER_REQUEST_TIMEOUT = 30.0
#: Length, in characters, from which a big-array reply needs the click step.
CLICK_THRESHOLD_CHARS = 12_000
#: Seconds to wait before the click step, as the reference flow does.
CLICK_DELAY = 1.0
#: Seconds a challenge page waits before step 8; a standalone Turnstile does not wait.
SMALL_FLOW_DELAY = 2.5
#: Text of a challenge page, still there when a submission was not accepted.
STILL_CHALLENGED = "Just a moment..."
#: Error code of a step refusing the browser of step 1, which the service has retired.
UA_NOT_SUPPORTED = "Cloudflare_UA_NOT_SUPPORTED"
#: Error code of a step refusing the Turnstile version of step 10, which the service has retired.
TURNSTILE_VERSION_NOT_SUPPORTED = "Cloudflare_TURNSTILE_VERSION_NOT_SUPPORTED"


class SyncSolver(Protocol):
    """What the workflows need from a client: the synchronous endpoint."""

    async def sync_solve[S](self, task: Task[S]) -> Solved[S]:
        """Run a task on the synchronous endpoint."""
        ...


@dataclass(frozen=True, slots=True)
class _EmbeddedTurnstile:
    """The Turnstile a challenge page embeds, with the state its steps 4 and 8 carry.

    Attributes:
        main_body: What the challenge page holds.
        first_flow_payload: The ``payload`` of step 3.
        script_payload: The ``payload`` of step 2.
    """

    main_body: CloudflareMainBody
    first_flow_payload: Any
    script_payload: Any


@dataclass(frozen=True, slots=True)
class _StandaloneTurnstile:
    """A standalone widget, whose step 4 carries its ``action`` and ``cdata``.

    Attributes:
        website_key: The widget's site key, its ``data-sitekey``.
        action: The widget's ``action``.
        cdata: The widget's ``cdata``.
    """

    website_key: str
    action: str
    cdata: str


async def cloudflare_browser(solver: SyncSolver, versions: CloudflareVersions) -> CloudflareBrowser:
    """Return the browser the workflows present, asking step 1 the first time.

    See :meth:`ezcapsolver.AsyncEzCapSolverClient.cloudflare_browser`.
    """
    return (await _kept_browser(solver, versions)).value


async def _kept_browser(
    solver: SyncSolver, versions: CloudflareVersions
) -> Kept[CloudflareBrowser]:
    """Return the browser to present, in the box a run drops it by once it is retired."""
    return await versions.browser.get(lambda: _fetch_browser(solver))


async def solve_cloudflare_challenge(
    solver: SyncSolver,
    versions: CloudflareVersions,
    session: lkrequest.Session,
    website_url: str,
    html: str,
) -> CloudflareClearance | None:
    """Clear the Cloudflare challenge ``html`` carries; ``None`` when it carries none.

    See :meth:`ezcapsolver.AsyncEzCapSolverClient.solve_cloudflare_challenge`.
    """
    site = SiteAddress.parse(website_url, "website_url")
    kind = classify(html)
    if kind is PageKind.PLAIN:
        logger.info("cloudflare did not challenge the page")
        return None
    kept = await _kept_browser(solver, versions)
    browser = Browser(session, kept.value)
    try:
        if kind is PageKind.CHALLENGE:
            clearance = await _challenge(solver, browser, site, html)
        else:
            clearance = await _jsd(solver, browser, site, html, kind)
    except ApiError as error:
        _forget_retired_browser(versions, kept, error)
        raise
    logger.info("cloudflare challenge passed, cookies=%d", len(clearance.cookies))
    return clearance


async def solve_cloudflare_turnstile_challenge(
    solver: SyncSolver,
    versions: CloudflareVersions,
    session: lkrequest.Session,
    website_url: str,
    website_key: str,
    *,
    action: str,
    cdata: str,
) -> CloudflareTurnstileToken:
    """Get a token for the standalone Turnstile widget ``website_key`` names.

    See :meth:`ezcapsolver.AsyncEzCapSolverClient.solve_cloudflare_turnstile_challenge`.
    """
    site = SiteAddress.parse(website_url, "website_url")
    kept = await _kept_browser(solver, versions)
    browser = Browser(session, kept.value)
    widget = _StandaloneTurnstile(website_key, action, cdata)
    try:
        token = await _turnstile_token(solver, versions, browser, site, widget)
    except ApiError as error:
        _forget_retired_browser(versions, kept, error)
        raise
    logger.info("cloudflare turnstile token issued")
    return CloudflareTurnstileToken(token=token, browser=kept.value)


def _forget_retired_browser(
    versions: CloudflareVersions, kept: Kept[CloudflareBrowser], error: ApiError
) -> None:
    """Drop the browser in ``kept`` when ``error`` reports it retired.

    The session belongs to the caller, so only the caller can start over with a
    new browser; the next ``cloudflare_browser()`` asks step 1 for one.
    """
    if error.error_code != UA_NOT_SUPPORTED:
        return
    versions.browser.discard(kept)
    logger.warning(
        "the service no longer supports the cloudflare browser %r; "
        "the next cloudflare_browser() asks step 1 for a new one",
        kept.value.user_agent,
    )


async def _turnstile_token(
    solver: SyncSolver,
    versions: CloudflareVersions,
    browser: Browser,
    site: SiteAddress,
    widget: _StandaloneTurnstile,
) -> str:
    """Work through the widget at the kept Turnstile version and return its token.

    When a step reports that version retired, step 10 is asked again and steps
    4 to 8 run once more on the new one, in the same session. A new version
    refused as well is dropped too, so the next run asks step 10 first.
    """
    version = await versions.turnstile_version.get(lambda: _fetch_turnstile_version(solver))
    try:
        return await _standalone_turnstile(solver, browser, site, widget, version.value)
    except ApiError as error:
        if not _forget_retired_version(versions, version, error, retrying=True):
            raise
    version = await versions.turnstile_version.get(lambda: _fetch_turnstile_version(solver))
    try:
        return await _standalone_turnstile(solver, browser, site, widget, version.value)
    except ApiError as error:
        _forget_retired_version(versions, version, error, retrying=False)
        raise


def _forget_retired_version(
    versions: CloudflareVersions, version: Kept[str], error: ApiError, *, retrying: bool
) -> bool:
    """Drop the kept ``version`` when ``error`` reports it retired, and tell whether it did."""
    if error.error_code != TURNSTILE_VERSION_NOT_SUPPORTED:
        return False
    versions.turnstile_version.discard(version)
    if retrying:
        logger.warning(
            "the service no longer supports the kept Turnstile version %r; "
            "asking step 10 again and retrying the widget once",
            version.value,
        )
    else:
        logger.warning(
            "the service no longer supports the Turnstile version %r either; "
            "the next run asks step 10 again",
            version.value,
        )
    return True


async def _standalone_turnstile(
    solver: SyncSolver,
    browser: Browser,
    site: SiteAddress,
    widget: _StandaloneTurnstile,
    now_version: str,
) -> str:
    """Run steps 4 to 8 on the widget's page at ``now_version`` and return the token."""
    page_url = turnstile_page_url(now_version, random_segment(), widget.website_key)
    return await _turnstile(solver, browser, site.website_url, page_url, widget)


async def _fetch_browser(solver: SyncSolver) -> CloudflareBrowser:
    """Step 1: the browser identity the service supports."""
    answer = await _step(solver, CloudflareTask(step=CloudflareStep.UA_VERSION))
    identity = CloudflareBrowser(
        user_agent=_required(answer.user_agent, 1, "user_agent"),
        sec_ch_ua=_required(answer.sec_ch_ua, 1, "sec_ch_ua"),
        sec_ch_ua_full_version=_required(
            answer.sec_ch_ua_full_version, 1, "sec_ch_ua_full_version"
        ),
        sec_ch_ua_full_version_list=_required(
            answer.sec_ch_ua_full_version_list, 1, "sec_ch_ua_full_version_list"
        ),
        accept_language=_required(answer.accept_language, 1, "accept_language"),
        sec_ch_ua_platform_version=_required(
            answer.sec_ch_ua_platform_version, 1, "sec_ch_ua_platform_version"
        ),
    )
    logger.info(
        "cloudflare step 1 named the browser to present; later runs reuse it: %s",
        identity.user_agent,
    )
    return identity


async def _fetch_turnstile_version(solver: SyncSolver) -> str:
    """Step 10: the Turnstile version the service supports."""
    answer = await _step(solver, CloudflareTask(step=CloudflareStep.TURNSTILE_VERSION))
    version = _required(answer.now_version, 10, "now_version")
    logger.info("cloudflare step 10 named the Turnstile version; later runs reuse it: %s", version)
    return version


async def _challenge(
    solver: SyncSolver, browser: Browser, site: SiteAddress, page: str
) -> CloudflareClearance:
    """The challenge page (``solve_normal_challenge``).

    Steps 2 and 3, the Turnstile the page embeds, then step 9 and the final
    submission back to the page.
    """
    headers = browser.headers
    origin, website_url = site.origin, site.website_url
    main_body = parse_challenge_page(page, origin)
    # Read up front: without it the final submission cannot be made, and finding
    # that out after step 9 would waste every step before it.
    submit_referer = site.submit_referer(challenge_token(main_body.c_upmd_tk))

    script = await browser.get(
        f"{origin}{main_body.url}",
        headers.challenge_script(main_body.concat_history_replace_state),
    )
    first_script = await _step(
        solver,
        CloudflareTask(
            step=CloudflareStep.FIRST_SCRIPT,
            sec_ch_ua_full_version=browser.identity.sec_ch_ua_full_version,
            website_url=website_url,
            first_script_text=_encode(_text(script)),
            main_body=main_body,
        ),
    )
    script_payload = _required(first_script.payload, 2, "payload")
    first_flow_url = _required(first_script.first_flow_url, 2, "first_flow_url")
    first_flow_body = _required(first_script.encode_payload, 2, "encodePayload")

    first_flow = await browser.post(
        first_flow_url,
        headers.challenge_flow(first_flow_body, main_body.c_h, origin, website_url),
        first_flow_body,
    )
    first_flow_data = await _step(
        solver,
        CloudflareTask(
            step=CloudflareStep.FIRST_FLOW,
            first_flow_5s=_text(first_flow),
            website_url=website_url,
            script_5s_payload=script_payload,
            script_5s_first_flow_url=first_flow_url,
            main_body=main_body,
        ),
    )
    embedded = _EmbeddedTurnstile(
        main_body=main_body,
        first_flow_payload=_required(first_flow_data.payload, 3, "payload"),
        script_payload=script_payload,
    )
    turn_page_url = _required(first_flow_data.turn_page_url, 3, "turnPageUrl")
    small_array = await _turnstile(solver, browser, website_url, turn_page_url, embedded)

    small_array_reply = await browser.post(
        first_flow_url,
        headers.challenge_flow(small_array, main_body.c_h, origin, website_url),
        small_array,
    )
    final = await _step(
        solver,
        CloudflareTask(
            step=CloudflareStep.FINAL_SUBMIT,
            small_array_response=_text(small_array_reply),
            script_5s_payload=script_payload,
            main_body=main_body,
        ),
    )
    form = _required(final.encode_payload, 9, "encodePayload")

    verdict = await browser.post(
        website_url, headers.challenge_submit(form, origin, submit_referer), form
    )
    body = _text(verdict)
    if verdict.status_code == 403 and STILL_CHALLENGED in body:
        raise CloudflareError(
            "the 5-second challenge was not cleared: the submission came back as the challenge page"
        )
    return CloudflareClearance(
        cookies=browser.cookies(website_url),
        # A redirect carries no page; the caller follows it with the cookies.
        body="" if verdict.status_code == 302 else body,
        browser=browser.identity,
    )


async def _jsd(
    solver: SyncSolver, browser: Browser, site: SiteAddress, page: str, kind: PageKind
) -> CloudflareClearance:
    """The JSD or precursor challenge (``solve_jsd``, ``scrawl_jsd_page``).

    Its script redirects once, within the site's origin; step 11 reads where it
    leads, and the submission it returns is posted back.
    """
    headers = browser.headers
    params = parse_jsd_params(page)
    main_js = (
        f"{site.origin}/cdn-cgi/challenge-platform/scripts/{kind.value}/main.js"
        f"?{urlencode({'ray': params.r})}"
    )
    redirect = await browser.get(main_js, headers.jsd_script())
    if redirect.status_code != 302:
        raise CloudflareError(
            f"the {kind.value} script answered {redirect.status_code} instead of a redirect"
        )
    location = redirect.headers.get("location")
    if not location:
        raise CloudflareError(f"the {kind.value} script redirect has no location")
    try:
        target = urljoin(main_js, location)
    except ValueError as error:
        raise CloudflareError(
            f"the {kind.value} script redirect {location!r} is not a valid URL: {error}"
        ) from None
    # Follow only a redirect that stays on the site's origin: one anywhere else
    # could aim the session at any host, internal ones included, and hand what
    # answers to step 11. Comparing text needs no second URL parser to agree
    # with lkrequest's: every parser ends the authority at the slash after the
    # origin.
    if not target.startswith(f"{site.origin}/"):
        raise CloudflareError(f"the {kind.value} script redirects off the site's origin")
    script = await browser.get(target, headers.jsd_script())

    answer = await _step(
        solver,
        CloudflareTask(
            step=CloudflareStep.JSD,
            sec_ch_ua_full_version=browser.identity.sec_ch_ua_full_version,
            jsd_page=CloudflareJsdPage(
                params_r=params.r,
                params_t=params.t,
                params_api=params.api,
                script_text=_encode(_text(script)),
            ),
            website_url=site.website_url,
            is_precursor=kind is PageKind.PRECURSOR,
        ),
    )
    finally_url = _required(answer.finally_url, 11, "finally_url")
    submission = _required(answer.encode_payload, 11, "encodePayload")

    verdict = await browser.post(finally_url, headers.jsd_submit(site.origin), submission)
    if verdict.status_code != 200:
        raise CloudflareError(
            f"the {kind.value} submission was rejected with status {verdict.status_code}"
        )
    return CloudflareClearance(
        cookies=browser.cookies(site.website_url), body="", browser=browser.identity
    )


async def _turnstile(
    solver: SyncSolver,
    browser: Browser,
    website_url: str,
    page_url: str,
    widget: _EmbeddedTurnstile | _StandaloneTurnstile,
) -> str:
    """Steps 4 to 8 on one Turnstile, shared by both workflows.

    Returns the ``encodePayload`` of step 8: the small-array payload of a
    challenge page, or the token of a standalone widget.
    """
    script = await _turnstile_script(solver, browser, website_url, page_url, widget)
    big_array_payload, big_array_body = await _big_array(
        solver, browser, website_url, page_url, script
    )
    reply, clicked = await _big_array_reply(
        solver, browser, page_url, script, big_array_payload, big_array_body
    )
    embedded = (
        {
            "first_flow_data_5s_payload": widget.first_flow_payload,
            "script_5s_payload": widget.script_payload,
        }
        if isinstance(widget, _EmbeddedTurnstile)
        else {}
    )
    if isinstance(widget, _EmbeddedTurnstile):
        await asyncio.sleep(SMALL_FLOW_DELAY)
    final = await _step(
        solver,
        CloudflareTask(
            step=CloudflareStep.SMALL_FLOW,
            small_flow=reply,
            is_click=clicked,
            turnstile_script_payload=script.payload,
            big_array_payload=big_array_payload,
            **embedded,
        ),
    )
    return _required(final.encode_payload, 8, "encodePayload")


async def _turnstile_script(
    solver: SyncSolver,
    browser: Browser,
    website_url: str,
    page_url: str,
    widget: _EmbeddedTurnstile | _StandaloneTurnstile,
) -> CloudflareTurnstileScript:
    """Load the Turnstile page and run step 4 on it."""
    page = await browser.get(page_url, browser.headers.turnstile_page(website_url))
    context: dict[str, Any]
    if isinstance(widget, _EmbeddedTurnstile):
        context = {
            "first_flow_data_5s_payload": widget.first_flow_payload,
            "main_body": widget.main_body,
        }
    else:
        # A standalone widget sends both, even empty.
        context = {"action": widget.action, "cdata": widget.cdata}
    answer = await _step(
        solver,
        CloudflareTask(
            step=CloudflareStep.TURNSTILE_SCRIPT,
            turnstile_page=_encode(_text(page)),
            website_url=website_url,
            first_flow_data_5s_turn_page_url=page_url,
            **context,
        ),
    )
    return CloudflareTurnstileScript(
        payload=_required(answer.payload, 4, "payload"),
        second_flow_url=_required(answer.second_flow_url, 4, "second_flow_url"),
        turnstile_ch=_required(answer.turnstile_ch, 4, "TurnstilecH"),
        encode_payload=_required(answer.encode_payload, 4, "encodePayload"),
    )


async def _big_array(
    solver: SyncSolver,
    browser: Browser,
    website_url: str,
    page_url: str,
    script: CloudflareTurnstileScript,
) -> tuple[Any, str]:
    """Post step 4's payload, then steps 5 and 6 around the three probes.

    Returns the ``payload`` and the ``encodePayload`` of step 6.
    """
    first_flow = await browser.post(
        script.second_flow_url,
        browser.headers.turnstile_flow(
            script.encode_payload, script.turnstile_ch, page_url, cookie_slot=True
        ),
        script.encode_payload,
    )
    probes = await _step(
        solver,
        CloudflareTask(
            step=CloudflareStep.TURNSTILE_FIRST_FLOW,
            website_url=website_url,
            turnstile_first_flow=_text(first_flow),
            first_flow_data_5s_turn_page_url=page_url,
            turnstile_script=script,
        ),
    )
    probe_payload = _required(probes.payload, 5, "payload")
    status_url = _required(probes.status_url, 5, "status_url")
    png_url = _required(probes.png_url, 5, "png_url")
    token_url = _required(probes.token_url, 5, "token_url")

    status = await _probe_status(browser, status_url)
    png = await _probe_image(browser, png_url, page_url)
    ok_token = await _probe_token(browser, token_url)
    big_array = await _step(
        solver,
        CloudflareTask(
            step=CloudflareStep.BIG_ARRAY_PAYLOAD,
            turnstile_first_flow_data_payload=probe_payload,
            png_base64=png,
            ok_token=ok_token,
            status=status,
            turnstile_script_payload=script.payload,
        ),
    )
    return (
        _required(big_array.payload, 6, "payload"),
        _required(big_array.encode_payload, 6, "encodePayload"),
    )


async def _big_array_reply(
    solver: SyncSolver,
    browser: Browser,
    page_url: str,
    script: CloudflareTurnstileScript,
    big_array_payload: Any,
    big_array_body: str,
) -> tuple[str, bool]:
    """Post the big-array payload and return the reply step 8 reads.

    A reply long enough to ask for a click runs step 7 after a pause, and the
    reply to its payload stands in. Whether step 7 ran comes back too, for
    step 8's ``is_click``.
    """
    headers = browser.headers
    reply = _text(
        await browser.post(
            script.second_flow_url,
            headers.turnstile_flow(
                big_array_body, script.turnstile_ch, page_url, cookie_slot=False
            ),
            big_array_body,
        )
    )
    if len(reply) < CLICK_THRESHOLD_CHARS:
        return reply, False
    logger.debug("the big-array reply asks for a click")
    await asyncio.sleep(CLICK_DELAY)
    click = await _step(
        solver,
        CloudflareTask(
            step=CloudflareStep.CLICK_PAYLOAD,
            big_array_response=reply,
            big_array_payload=big_array_payload,
            first_flow_data_5s_turn_page_url=page_url,
            turnstile_script=script,
        ),
    )
    click_body = _required(click.encode_payload, 7, "encodePayload")
    click_reply = await browser.post(
        script.second_flow_url,
        headers.turnstile_flow(click_body, script.turnstile_ch, page_url, cookie_slot=True),
        click_body,
    )
    return _text(click_reply), True


async def _probe_status(browser: Browser, url: str) -> str:
    """Return ``status_<code>`` of ``status_url`` (``get_status``)."""
    reply = await _get_with_retry(browser, url, browser.headers.status_probe())
    return f"status_{reply.status_code}"


async def _probe_image(browser: Browser, url: str, referer: str) -> str:
    """Return the probe image at ``png_url`` as base64 (``get_png``).

    An empty body, or one that is not a PNG, ends the run.
    """
    reply = await _get_with_retry(browser, url, browser.headers.image_probe(referer))
    if not reply.content:
        raise CloudflareError("the probe image is empty")
    content_type = (reply.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type != "image/png":
        raise CloudflareError(f"the probe image is {content_type!r}, not a PNG")
    return base64.b64encode(reply.content).decode("ascii")


async def _probe_token(browser: Browser, url: str) -> str:
    """Return the ``cf-chl-peek`` header of ``token_url`` (``get_ok_token``).

    A failed request or a missing header gives an empty string: the flow goes
    on without it.
    """
    try:
        reply = await browser.get(url, browser.headers.token_probe())
    except CloudflareBrowserRequestError as error:
        logger.debug("the token probe failed, going on without its token: %s", error)
        return ""
    return (reply.headers.get("cf-chl-peek") or "").strip()


async def _get_with_retry(browser: Browser, url: str, headers: Headers) -> lkrequest.Response:
    """Send a GET, retrying once when the request fails, as the reference probes do."""
    try:
        return await browser.get(url, headers)
    except CloudflareBrowserRequestError as error:
        logger.debug("retrying a failed cloudflare probe: %s", error)
    return await browser.get(url, headers)


async def _step(solver: SyncSolver, task: CloudflareTask) -> CloudflareSolution:
    """Run one ``CloudFlareTaskProxyless`` step and return its solution.

    A failure is logged with the step's number, which the error does not carry,
    and raised.
    """
    logger.debug("running cloudflare step %d", task.step)
    try:
        return (await solver.sync_solve(task)).solution
    except EzCaptchaError as error:
        logger.warning("cloudflare step %d failed: %s", task.step, error)
        raise


class Browser:
    """Browser side of a run: the caller's session and the identity it presents.

    Attributes:
        identity: The browser every request presents.
        headers: The header sets of that browser.
    """

    __slots__ = ("_session", "headers", "identity")

    def __init__(self, session: lkrequest.Session, identity: CloudflareBrowser) -> None:
        """Send through ``session``, which stays open: it belongs to the caller."""
        self._session = session
        self.identity = identity
        self.headers = HeaderSets(identity)

    async def get(self, url: str, headers: Headers) -> lkrequest.Response:
        """Send a GET. The status is not checked; the flow reads it itself."""
        return await self._send(url, headers, None)

    async def post(self, url: str, headers: Headers, body: str) -> lkrequest.Response:
        """Send a POST with a text body. The status is not checked."""
        return await self._send(url, headers, body.encode("utf-8"))

    def cookies(self, url: str) -> dict[str, str]:
        """Return the cookies the session holds for ``url``; the first of a name wins."""
        cookies: dict[str, str] = {}
        for name, value in self._session.get_cookies(url):
            cookies.setdefault(name, value)
        return cookies

    async def _send(self, url: str, headers: Headers, body: bytes | None) -> lkrequest.Response:
        """Send a request with its headers in exactly the order given.

        The Chrome preset carries a header order of its own, which would move
        every header it does not know to the end, so each request names its
        order. A failure is raised with the transport error as its cause.
        """
        method = "GET" if body is None else "POST"
        order = [name for name, _ in headers]
        try:
            if body is None:
                return await self._session.get(
                    url, headers=headers, header_order=order, timeout=BROWSER_REQUEST_TIMEOUT
                )
            return await self._session.post(
                url,
                headers=headers,
                header_order=order,
                body=body,
                timeout=BROWSER_REQUEST_TIMEOUT,
            )
        except lkrequest.RequestError as error:
            raise CloudflareBrowserRequestError(f"{method} {url} failed: {error}") from error


def _text(response: lkrequest.Response) -> str:
    """Decode a response body leniently."""
    return response.content.decode("utf-8", errors="replace")


def _encode(text: str) -> str:
    """Base64 of text, the way pages and scripts travel to the service."""
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _required[T](value: T | None, step: int, field: str) -> T:
    """Return a field the next step needs from a step's answer."""
    if value is None:
        raise CloudflareError(f"step {step} returned no {field}")
    return value
