"""The Cloudflare workflows, following the reference flow ``CloudFlare.py`` (v0.2).

The reference flow is one class in one file. This module is the same flow as
functions, under the same names and in the same order, so a new reference
version can be compared with it section by section. What the SDK adds stands
where the reference flow sets up its instance, after the dataclasses:

- :class:`BrowserSession` sends every browser-side request through the
  caller's session, with the headers in exactly their order. Its ``identity``
  holds what the reference flow keeps in ``self.user_agent`` and the other
  header fields.
- :class:`CloudflareVersions` keeps what steps 1 and 10 named for the life of
  a client; the reference flow asks for both when it is built.
- :func:`post_to_ez` runs a step through the client, and :func:`required`
  checks that its answer holds a field the next step needs.
- :func:`is_site_path` keeps the addresses a challenge page names on the
  page's site, and :func:`scrawl_jsd_page` follows its redirect only within
  the site; the reference flow requests them wherever they point.

The client methods import this module on first use: it needs the ``cf`` extra,
and ``import ezcapsolver`` must work without it. ``README.md`` in this
directory describes the flows, and where they differ from the reference flow
on purpose.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from time import monotonic
from typing import Any, Protocol
from urllib.parse import urlencode, urljoin, urlsplit

import json5
import lkrequest
import zstandard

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
from .models import CloudflareBrowser, CloudflareClearance, CloudflareTurnstileToken

logger = logging.getLogger("ezcapsolver")

# The assignment of the challenge page's options object.
_OPTIONS_START = re.compile(r"window\s*\.\s*_cf_chl_opt\s*=\s*")
# A single- or double-quoted JavaScript string literal, escapes and line
# continuations included.
_JS_STRING = r"'(?:\\(?:\r\n|[\s\S])|[^'\\\r\n])*'|\"(?:\\(?:\r\n|[\s\S])|[^\"\\\r\n])*\""
# The challenge script address the page loads, as ``.src = '...'``.
_SCRIPT_URL = re.compile(r"\.\s*src\s*=\s*(" + _JS_STRING + r")")
# The path the page rewrites its address to while the challenge runs.
_HISTORY = re.compile(
    r"\bhistory\s*\.\s*replaceState\s*\(\s*null\s*,\s*null\s*,\s*(" + _JS_STRING + r")"
)

# What follows a value that is only part of a larger expression: comments and
# whitespace, then an operator, a member access, a call, or in / instanceof.
_EXPRESSION_SUFFIX = re.compile(
    r"(?:\s|//[^\r\n]*|/\*[\s\S]*?\*/)*(?:[.(\[?:,+*/%<>=!&|^\x60-]|\b(?:in|instanceof)\b)"
)
# Options a challenge page must carry, each as a non-empty string. mdrd may be
# left out, but must be a string when it is there.
_REQUIRED_OPTIONS = (
    "cvId",
    "cZone",
    "cType",
    "cRay",
    "cH",
    "cUPMDTk",
    "cFPWv",
    "cITimeS",
    "fa",
    "md",
)

# The challenge token inside cUPMDTk.
_CHALLENGE_TOKEN = re.compile(r"__cf_chl_tk=[^\s&]*")
# The call a precursor challenge page computes some options with.
_PRECURSOR_BTOA = re.compile(r"btoa\s*\(\s*String\s*\(\s*(\d+)\s*\)\s*\)")
# The desc parameter of a Server-Timing header.
_SERVER_TIMING_DESC = re.compile(r'(?i)(?:^|;)[ \t]*desc[ \t]*=[ \t]*"([^"]*)"')


def _replace_precursor_btoa(source: str) -> str:
    """Replace each ``btoa(String(<digits>))`` outside strings and comments by its result.

    A precursor challenge page computes some options with that call, which a
    static reader cannot run. Each call becomes the JSON string it evaluates
    to, the base64 of the digits, so ``json5`` reads the object as before.
    Strings and comments are copied unchanged, and a number beyond
    ``Number.MAX_SAFE_INTEGER`` is left as it is.
    """
    output: list[str] = []
    index = 0
    length = len(source)
    while index < length:
        character = source[index]
        # A string literal: copy it through its closing quote, escapes included.
        if character in "'\"":
            quote = character
            output.append(character)
            index += 1
            while index < length:
                current = source[index]
                output.append(current)
                index += 1
                if current == "\\" and index < length:
                    output.append(source[index])
                    index += 1
                    continue
                if current == quote:
                    break
            continue
        # A line comment: copy it through the end of its line.
        if source.startswith("//", index):
            line_end = source.find("\n", index)
            if line_end == -1:
                output.append(source[index:])
                break
            output.append(source[index : line_end + 1])
            index = line_end + 1
            continue
        # A block comment: copy it through its closing "*/".
        if source.startswith("/*", index):
            comment_end = source.find("*/", index + 2)
            if comment_end == -1:
                output.append(source[index:])
                break
            output.append(source[index : comment_end + 2])
            index = comment_end + 2
            continue
        # The call can only start where an identifier does.
        previous = source[index - 1] if index else ""
        starts_identifier = character.isalpha() or character in "_$"
        if starts_identifier and not (previous.isalnum() or previous in "_$"):
            match = _PRECURSOR_BTOA.match(source, index)
            if match is not None:
                timestamp = int(match.group(1))
                # Number.MAX_SAFE_INTEGER, the largest integer JavaScript holds exactly.
                if timestamp <= 9007199254740991:
                    encoded = base64.b64encode(str(timestamp).encode("utf-8")).decode("ascii")
                    output.append(json.dumps(encoded))
                    index = match.end()
                    continue
        output.append(character)
        index += 1
    return "".join(output)


# ChallengeResponse is CloudflareMainBody in tasks.py: steps 2, 3, 4 and 9 take it.


@dataclass(frozen=True, slots=True)
class FirstScriptResponse:
    """What step 2 returns.

    Attributes:
        payload: The ``payload`` of step 2, for steps 3, 8 and 9.
        first_flow_url: Where the page's flow payloads are posted.
        encode_payload: The first payload to post there.
    """

    payload: Any
    first_flow_url: str
    encode_payload: str


@dataclass(frozen=True, slots=True)
class FirstFlowResponse:
    """What step 3 returns.

    Attributes:
        payload: The ``payload`` of step 3, for steps 4 and 8.
        turn_page_url: The Turnstile page the challenge page embeds; empty when
            it embeds none.
    """

    payload: Any
    turn_page_url: str


# TurnstileScriptResponse is CloudflareTurnstileScript in tasks.py: steps 5 and 7 take it.


@dataclass(frozen=True, slots=True)
class TurnstileFirstFlowResponse:
    """What step 5 returns: its payload, and the three addresses to probe.

    Attributes:
        payload: The ``payload`` of step 5, for step 6.
        token_url: Where the token probe goes.
        status_url: Where the status probe goes.
        png_url: Where the probe image is.
    """

    payload: Any
    token_url: str
    status_url: str
    png_url: str


@dataclass(frozen=True, slots=True)
class PngResponse:
    """What the image probe found (``get_png``).

    Attributes:
        png_base64: The image, base64-encoded.
        server_timing_desc: The ``desc`` of the image's ``Server-Timing``
            header; empty when it has none.
    """

    png_base64: str
    server_timing_desc: str


@dataclass(frozen=True, slots=True)
class BigArrayPayloadResponse:
    """What step 6 returns.

    Attributes:
        payload: The ``payload`` of step 6, for steps 7 and 8.
        encode_payload: The big-array payload to post.
    """

    payload: Any
    encode_payload: str


# EncodedPayloadResponse is the str of its encodePayload, as steps 7, 8 and 9 return it.
# JsdPageResponse is CloudflareJsdPage in tasks.py: step 11 takes it.


@dataclass(frozen=True, slots=True)
class JsdPayloadResponse:
    """What step 11 returns.

    Attributes:
        finally_url: Where to post the submission.
        encode_payload: The submission.
    """

    finally_url: str
    encode_payload: str


# The reference flow's CloudFlare instance holds the client key and the API
# address (SyncSolver here), what steps 1 and 10 named (CloudflareVersions) and
# the header fields every request sends (the identity of BrowserSession).


class SyncSolver(Protocol):
    """What the workflows need from a client: the synchronous endpoint."""

    async def sync_solve[S](self, task: Task[S]) -> Solved[S]:
        """Run a task on the synchronous endpoint."""
        ...


#: Asks step 1 or 10 again and keeps the new answer, as the reference flow's
#: ``get_support_ua_version`` and ``get_support_version`` do.
type Refresh = Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True, eq=False)
class Kept[T]:
    """A kept answer, in a box of its own.

    A run that finds its answer retired drops it by the box it was given, so
    it can only drop the answer it used. Comparing the answers themselves
    would not do: a Turnstile version is often a single letter, and CPython
    shares one object between equal single-character strings, so an equal
    answer that another run has just fetched would be dropped too.

    Attributes:
        value: The answer.
    """

    value: T


class Cached[T]:
    """One answer of the service: fetched on first use, kept until a step reports it retired."""

    __slots__ = ("_kept", "_lock")

    def __init__(self) -> None:
        """Start empty; the first caller fetches."""
        self._lock = asyncio.Lock()
        self._kept: Kept[T] | None = None

    async def get(self, fetch: Callable[[], Awaitable[T]]) -> Kept[T]:
        """Return the kept answer, or the one ``fetch`` returns when there is none.

        The lock is held while ``fetch`` runs, so callers arriving meanwhile wait
        for its answer instead of paying for one of their own. A failed fetch
        keeps nothing, and the next caller fetches again.
        """
        async with self._lock:
            if self._kept is None:
                self._kept = Kept(await fetch())
            return self._kept

    def discard(self, retired: Kept[T]) -> None:
        """Drop ``retired``, which a step reported no longer supported.

        The next :meth:`get` fetches a replacement. A replacement another run
        already fetched is kept, so runs that ran into the same retired answer
        together pay for one new one. Nothing awaits between the check and the
        drop, so no other task can step in between them.
        """
        if self._kept is retired:
            self._kept = None


class CloudflareVersions:
    """What steps 1 and 10 named, kept for the life of one client.

    Every step is billed, and both answers hold until the service retires
    them, so the client asks again only when a step reports one retired.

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


class BrowserSession:
    """The caller's session, and the browser identity every request presents.

    Attributes:
        identity: The browser every request presents.
    """

    __slots__ = ("_session", "identity")

    def __init__(self, session: lkrequest.Session, identity: CloudflareBrowser) -> None:
        """Send through ``session``. It stays open, because it belongs to the caller."""
        self._session = session
        self.identity = identity

    async def get(self, url: str, headers: dict[str, str]) -> lkrequest.Response:
        """Send a GET with ``headers``, in their order. The status is not checked."""
        return await self._send(url, headers, None)

    async def post(self, url: str, headers: dict[str, str], body: bytes) -> lkrequest.Response:
        """Send a POST of ``body`` with ``headers``, in their order. The status is not checked."""
        return await self._send(url, headers, body)

    def cookies(self, url: str) -> dict[str, str]:
        """Return the cookies the session holds for ``url``; the first of a name wins."""
        cookies: dict[str, str] = {}
        for name, value in self._session.get_cookies(url):
            cookies.setdefault(name, value)
        return cookies

    async def _send(
        self, url: str, headers: dict[str, str], body: bytes | None
    ) -> lkrequest.Response:
        """Send a request with its headers in exactly the given order, within 30 seconds.

        The Chrome preset has a header order of its own, which moves every
        header it does not know to the end, so each request passes its own
        order. A transport failure is raised as a
        :class:`~ezcapsolver.ext.CloudflareBrowserRequestError`, with the
        original error as its cause.
        """
        method = "GET" if body is None else "POST"
        order = list(headers)
        try:
            if body is None:
                return await self._session.get(url, headers=headers, header_order=order, timeout=30)
            return await self._session.post(
                url, headers=headers, header_order=order, body=body, timeout=30
            )
        except lkrequest.RequestError as error:
            raise CloudflareBrowserRequestError(f"{method} {url} failed: {error}") from error


async def cloudflare_browser(solver: SyncSolver, versions: CloudflareVersions) -> CloudflareBrowser:
    """Return the browser the workflows present, running step 1 the first time.

    See :meth:`ezcapsolver.AsyncEzCapSolverClient.cloudflare_browser`.
    """
    return (await _kept_browser(solver, versions)).value


async def _kept_browser(
    solver: SyncSolver, versions: CloudflareVersions
) -> Kept[CloudflareBrowser]:
    """Return the kept browser, running step 1 when there is none yet.

    It comes in the box it is kept in, so a run that finds it retired drops
    exactly the one it used.
    """
    return await versions.browser.get(lambda: get_support_ua_version(solver))


async def _kept_turnstile_version(solver: SyncSolver, versions: CloudflareVersions) -> Kept[str]:
    """Return the kept Turnstile version, running step 10 when there is none yet."""
    return await versions.turnstile_version.get(lambda: get_support_version(solver))


async def _renew_browser(
    solver: SyncSolver, versions: CloudflareVersions, retired: Kept[CloudflareBrowser]
) -> None:
    """Drop the browser a step refused, and ask step 1 for a new one at once.

    The session belongs to the caller, so the run itself is not retried: the
    caller opens a session for the new browser, which the next
    ``cloudflare_browser()`` returns without another step 1.
    """
    versions.browser.discard(retired)
    logger.warning(
        "the service no longer supports the cloudflare browser %r; asking step 1 for a new one",
        retired.value.user_agent,
    )
    await _kept_browser(solver, versions)


async def _renew_turnstile_version(
    solver: SyncSolver, versions: CloudflareVersions, retired: Kept[str]
) -> None:
    """Drop the Turnstile version step 4 refused, and ask step 10 for a new one at once.

    The run is not retried; the next one loads the widget at the new version.
    """
    versions.turnstile_version.discard(retired)
    logger.warning(
        "the service no longer supports the Turnstile version %r; asking step 10 for a new one",
        retired.value,
    )
    await _kept_turnstile_version(solver, versions)


async def get_support_ua_version(solver: SyncSolver) -> CloudflareBrowser:
    """Step 1: the browser identity the service supports (``get_support_ua_version``)."""
    ua_solution = await post_to_ez(solver, CloudflareTask(step=CloudflareStep.UA_VERSION))
    browser = CloudflareBrowser(
        user_agent=required(ua_solution.user_agent, 1, "user_agent"),
        sec_ch_ua=required(ua_solution.sec_ch_ua, 1, "sec_ch_ua"),
        sec_ch_ua_full_version=required(
            ua_solution.sec_ch_ua_full_version, 1, "sec_ch_ua_full_version"
        ),
        sec_ch_ua_full_version_list=required(
            ua_solution.sec_ch_ua_full_version_list, 1, "sec_ch_ua_full_version_list"
        ),
        accept_language=required(ua_solution.accept_language, 1, "accept_language"),
        sec_ch_ua_platform_version=required(
            ua_solution.sec_ch_ua_platform_version, 1, "sec_ch_ua_platform_version"
        ),
    )
    logger.info(
        "cloudflare step 1 named the browser to present; later runs reuse it: %s",
        browser.user_agent,
    )
    return browser


async def get_support_version(solver: SyncSolver) -> str:
    """Step 10: the Turnstile version the service supports (``get_support_version``)."""
    version_solution = await post_to_ez(
        solver, CloudflareTask(step=CloudflareStep.TURNSTILE_VERSION)
    )
    now_version = required(version_solution.now_version, 10, "now_version")
    logger.info(
        "cloudflare step 10 named the Turnstile version; later runs reuse it: %s", now_version
    )
    return now_version


async def post_to_ez(solver: SyncSolver, task: CloudflareTask) -> CloudflareSolution:
    """Run one step and return its answer (``post_to_ez``).

    A failed step is logged with its number, because the error does not say
    which step it came from, and then raised as it is.
    """
    logger.debug("running cloudflare step %d", task.step)
    try:
        return (await solver.sync_solve(task)).solution
    except EzCaptchaError as error:
        logger.warning("cloudflare step %d failed: %s", task.step, error)
        raise


def required[T](value: T | None, step: int, field: str) -> T:
    """Return a field of a step's answer that the flow needs.

    ``field`` is the field's name on the wire, which the error names when the
    step left it out.
    """
    if value is None:
        raise CloudflareError(f"step {step} returned no {field}")
    return value


def page_error(detail: str) -> CloudflareError:
    """Return the error about a page the flow cannot read."""
    return CloudflareError(f"challenge page: {detail}")


def is_site_path(address: str) -> bool:
    r"""Whether an address a challenge page names is a path on the page's own site.

    The flow appends both addresses to the site as text, so each must start with
    a single ``/``. Anything else moves the address off the site: ``@host`` turns
    the site into userinfo, ``.suffix`` or ``suffix`` extends its host, and
    ``:port`` changes its port. A leading ``//`` or ``/\`` would name another
    host to any URL resolver, such as a browser's, and so would one hidden
    behind a tab or a newline, which URL parsers drop.
    """
    return (
        address.startswith("/")
        and not address.startswith(("//", "/\\"))
        and not any(character in address for character in "\t\n\r")
    )


def scrape_5s_first_page(html: str, domain_full: str) -> CloudflareMainBody:
    """Read a challenge page into the ``main_body`` the steps take (``scrape_5s_first_page``).

    Every rule follows the reference flow, so the same pages pass and fail. The
    page assigns its options as a JavaScript object literal, which ``json5``
    reads just as the reference flow does, stopping where the object ends.
    ``domain_full`` is the page address; the history path is appended to its
    origin.
    """
    if "cf_chl_rt_tk" not in html:
        raise page_error("no 5-second challenge found")
    options_match = _OPTIONS_START.search(html)
    if options_match is None:
        raise page_error("window._cf_chl_opt not found")
    try:
        script = _replace_precursor_btoa(html[options_match.end() :].split("</script>", 1)[0])
        options, parse_error, options_end = json5.parse(script, consume_trailing=False)
    except (ValueError, OverflowError, RecursionError) as failure:
        raise page_error(f"window._cf_chl_opt cannot be read: {failure}") from None
    if (
        parse_error
        or not isinstance(options, dict)
        or _EXPRESSION_SUFFIX.match(script, options_end)
    ):
        raise page_error("window._cf_chl_opt is not a static object")
    for key in _REQUIRED_OPTIONS:
        value = options.get(key)
        if not isinstance(value, str) or not value:
            raise page_error(f"option {key} is missing or is not a non-empty string")
    if "mdrd" in options and not isinstance(options["mdrd"], str):
        raise page_error("option mdrd is not a string")

    def read_address(pattern: re.Pattern[str], what: str) -> str:
        """Decode the first string literal ``pattern`` captures after the options object.

        The search starts at ``options_end`` inside the whole script rather than
        in a slice, so a word boundary there still sees the text before it.
        ``what`` names the address in the error. The address must be a path on
        the page's own site; see :func:`is_site_path`.
        """
        address_match = pattern.search(script, options_end)
        if address_match is None:
            raise page_error(f"{what} not found")
        try:
            address, address_error, _ = json5.parse(address_match[1])
        except (ValueError, OverflowError, RecursionError) as failure:
            raise page_error(f"{what} cannot be read: {failure}") from None
        if address_error or not isinstance(address, str) or not address:
            raise page_error(f"{what} is empty or not a string")
        if not is_site_path(address):
            raise page_error(f"{what} is not a path on the site")
        return address

    script_url = read_address(_SCRIPT_URL, "challenge script address")
    history_path = read_address(_HISTORY, "history path")
    _, token_separator, token_tail = history_path.partition("cf_chl_rt_tk=")
    if not token_separator or not token_tail.split("&", 1)[0].split("#", 1)[0]:
        raise page_error("the history path has no cf_chl_rt_tk token")

    # The page's scheme://host[:port], serialised the way a browser does: the
    # host IDNA-encoded, an IPv6 host in brackets, the scheme's default port left out.
    default_ports = {"http": 80, "https": 443, "ws": 80, "wss": 443, "ftp": 21}
    try:
        page_url = urlsplit(domain_full)
        if page_url.scheme not in default_ports or not page_url.hostname:
            raise page_error(f"the page address {domain_full!r} is not a usable URL")
        host = page_url.hostname.encode("idna").decode("ascii")
        if any(character.isspace() or character in "\\%#/?" for character in host):
            raise page_error(f"the page address {domain_full!r} has an invalid host")
        host = f"[{host}]" if ":" in host else host
        port = page_url.port
    except ValueError as error:
        # A malformed bracketed host, a host IDNA rejects, or a port out of range.
        raise page_error(f"the page address {domain_full!r} is not a valid URL: {error}") from None
    port_suffix = f":{port}" if port is not None and port != default_ports[page_url.scheme] else ""
    origin = f"{page_url.scheme}://{host}{port_suffix}"

    try:
        # Non-ASCII goes out as \uXXXX escapes, json.dumps's default.
        payload_json = json.dumps(options, separators=(",", ":"), allow_nan=False)
    except (ValueError, OverflowError, RecursionError) as failure:
        raise page_error(f"window._cf_chl_opt cannot be re-encoded: {failure}") from None
    return CloudflareMainBody(
        payload=base64.b64encode(payload_json.encode("utf-8")).decode("ascii"),
        url=script_url,
        c_h=options["cH"],
        c_upmd_tk=options["cUPMDTk"],
        concat_history_replace_state=origin + history_path,
    )


async def scrawl_jsd_page(
    session: BrowserSession, page_html: str, domain: str, *, is_precursor: bool
) -> CloudflareJsdPage:
    """Read the page's parameters and load its script (``scrawl_jsd_page``).

    The parameters are read by fixed markers rather than a parser, as the
    reference flow does, so the same pages pass and fail. ``main.js`` answers
    with a redirect to the script itself, which is followed when it stays on
    the page's site. ``domain`` is the page's ``scheme://netloc``.
    """
    _, params_marker, params_source = page_html.partition("window.__CF$cv$params={")
    params_object, object_end, _ = params_source.partition("}")
    if not params_marker or not object_end:
        raise page_error("the __CF$cv$params assignment is missing")
    if not params_object.startswith("r:'"):
        raise page_error("r of __CF$cv$params is missing or empty")
    params_r, r_quote, _ = params_object[3:].partition("'")
    if not r_quote or not params_r:
        raise page_error("r of __CF$cv$params is missing or empty")

    params_t = ""
    _, t_marker, t_source = params_object.partition(",t:")
    if t_marker:
        if not t_source.startswith("'"):
            raise page_error("t of __CF$cv$params must be a quoted string")
        params_t, t_quote, _ = t_source[1:].partition("'")
        if not t_quote:
            raise page_error("t of __CF$cv$params must be a quoted string")
    params_api = ",api:" in params_object

    script_kind = "precursor" if is_precursor else "jsd"
    main_js_url = urljoin(domain, f"/cdn-cgi/challenge-platform/scripts/{script_kind}/main.js")
    main_js_url += "?" + urlencode({"ray": params_r})
    identity = session.identity
    headers = {
        "sec-ch-ua-platform": '"Windows"',
        "user-agent": identity.user_agent,
        "sec-ch-ua": identity.sec_ch_ua,
        "sec-ch-ua-mobile": "?0",
        "accept": "*/*",
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "no-cors",
        "sec-fetch-dest": "script",
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": identity.accept_language,
    }

    async def get_script_response(request_url: str) -> lkrequest.Response:
        """Load one of the two scripts with ``headers``.

        A status of 0 means the proxy failed, which ends the run.
        """
        script_response = await session.get(request_url, headers)
        if script_response.status_code == 0:
            logger.debug("the proxy failed on %s: %s", request_url, script_response.text())
            raise CloudflareBrowserRequestError(f"GET {request_url} failed: proxy error (status 0)")
        return script_response

    response = await get_script_response(main_js_url)
    if response.status_code != 302:
        raise CloudflareError(
            f"the {script_kind} script answered {response.status_code} instead of a redirect"
        )

    location = response.headers.get("location")
    if not location:
        raise CloudflareError(f"the {script_kind} script redirect has no location")
    try:
        redirect_url = urljoin(main_js_url, location)
    except ValueError as error:
        raise CloudflareError(
            f"the {script_kind} script redirect {location!r} is not a valid URL: {error}"
        ) from None
    # Follow only a redirect that stays on the page's site: one anywhere else
    # could aim the session at any host, internal ones included, and hand what
    # answers to step 11. Comparing text needs no second URL parser to agree
    # with lkrequest's: whatever authority a parser reads, it ends no later
    # than the slash after domain, which both addresses share.
    if not redirect_url.startswith(f"{domain}/"):
        raise CloudflareError(f"the {script_kind} script redirects off the site's origin")
    redirected_response = await get_script_response(redirect_url)
    script_text = base64.b64encode(redirected_response.text().encode("utf-8")).decode("ascii")
    return CloudflareJsdPage(
        params_r=params_r, params_t=params_t, params_api=params_api, script_text=script_text
    )


def gen_turnstile_random_value() -> str:
    """Return the per-load segment of a Turnstile page address (``GenTurnstileRandomValue``).

    It is five characters drawn from ``[a-z0-9]``.
    """
    return "".join(random.choices("abcdefghijklmnopqrstuvwxyz0123456789", k=5))


def fix_url_path(url: str) -> str:
    """Give an address ``/`` as its path when it has none (``fix_url_path``).

    ``https://example.com`` becomes ``https://example.com/``, and
    ``https://example.com?a=1`` becomes ``https://example.com/?a=1``.
    """
    protocol_end = url.find("://")
    if protocol_end < 0:
        return url
    authority_start = protocol_end + 3
    # The authority ends at the first "/", "?" or "#" after it, or with the address.
    authority_end = len(url)
    for separator in "/?#":
        position = url.find(separator, authority_start)
        if 0 <= position < authority_end:
            authority_end = position
    if authority_end > authority_start and url[authority_end : authority_end + 1] != "/":
        return f"{url[:authority_end]}/{url[authority_end:]}"
    return url


async def solve_cloudflare_challenge(
    solver: SyncSolver,
    versions: CloudflareVersions,
    session: lkrequest.Session,
    website_url: str,
    html: str,
) -> CloudflareClearance | None:
    """Clear the Cloudflare challenge ``html`` carries; ``None`` when it carries none.

    This is the reference flow's ``solve_cloudflare_challenge``. See
    :meth:`ezcapsolver.AsyncEzCapSolverClient.solve_cloudflare_challenge`.
    """
    domain_full = fix_url_path(website_url)
    try:
        website_parts = urlsplit(domain_full)
    except ValueError as error:
        raise CloudflareError(f"website_url {website_url!r} is not a valid URL: {error}") from None
    domain = f"{website_parts.scheme}://{website_parts.netloc}"

    if "cf_chl_rt_tk" not in html and "__CF$cv$params=" not in html:
        logger.info("cloudflare did not challenge the page")
        return None
    kept = await _kept_browser(solver, versions)
    browser = BrowserSession(session, kept.value)
    get_support_ua_version = partial(_renew_browser, solver, versions, kept)
    if "cf_chl_rt_tk" in html:
        clearance = await solve_normal_challenge(
            solver, browser, html, domain_full, domain, get_support_ua_version
        )
    else:
        clearance = await solve_jsd(
            solver, browser, html, domain_full, domain, get_support_ua_version
        )
    logger.info("cloudflare challenge passed, cookies=%d", len(clearance.cookies))
    return clearance


async def solve_jsd(
    solver: SyncSolver,
    session: BrowserSession,
    page: str,
    domain_full: str,
    domain: str,
    get_support_ua_version: Refresh,
) -> CloudflareClearance:
    """Clear a JSD or precursor page (``solve_jsd``).

    In order:

    1. Read ``window.__CF$cv$params`` from the page and load its script
       (``scrawl_jsd_page``).
    2. Step 11 reads the script and returns the submission and where to post
       it.
    3. Post the submission. A 200 means the session now holds the clearance
       cookies.

    When step 11 refuses the browser, ``get_support_ua_version`` asks step 1
    for a new one before the error is raised, as the reference flow does.
    """
    is_precursor = "/scripts/precursor" in page
    jsd_page = await scrawl_jsd_page(session, page, domain, is_precursor=is_precursor)

    try:
        jsd_solution = await post_to_ez(
            solver,
            CloudflareTask(
                step=CloudflareStep.JSD,
                sec_ch_ua_full_version=session.identity.sec_ch_ua_full_version,
                jsd_page=jsd_page,
                website_url=domain_full,
                is_precursor=is_precursor,
            ),
        )
    except ApiError as error:
        if error.error_code == "Cloudflare_UA_NOT_SUPPORTED":
            await get_support_ua_version()
        raise

    jsd_payload = JsdPayloadResponse(
        finally_url=required(jsd_solution.finally_url, 11, "finally_url"),
        encode_payload=required(jsd_solution.encode_payload, 11, "encodePayload"),
    )
    identity = session.identity
    headers = {
        "sec-ch-ua-platform": '"Windows"',
        "user-agent": identity.user_agent,
        "sec-ch-ua": identity.sec_ch_ua,
        "content-type": "text/plain;charset=UTF-8",
        "sec-ch-ua-mobile": "?0",
        "accept": "*/*",
        "origin": domain,
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": identity.accept_language,
        "priority": "u=1, i",
    }
    response = await session.post(
        jsd_payload.finally_url, headers, jsd_payload.encode_payload.encode("utf-8")
    )
    if response.status_code != 200:
        kind = "precursor" if is_precursor else "jsd"
        raise CloudflareError(
            f"the {kind} submission was rejected with status {response.status_code}"
        )

    return CloudflareClearance(
        cookies=session.cookies(domain_full), body="", browser=session.identity
    )


async def get_5s_script(session: BrowserSession, script_url: str, referer: str) -> str:
    """Load the challenge script and return it as base64 (``get_5s_script``)."""
    identity = session.identity
    headers = {
        "sec-ch-ua-full-version-list": identity.sec_ch_ua_full_version_list,
        "sec-ch-ua-platform": '"Windows"',
        "sec-ch-ua": identity.sec_ch_ua,
        "sec-ch-ua-bitness": '"64"',
        "sec-ch-ua-model": '""',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-arch": '"x86"',
        "sec-ch-ua-full-version": identity.sec_ch_ua_full_version,
        "user-agent": identity.user_agent,
        "sec-ch-ua-platform-version": identity.sec_ch_ua_platform_version,
        "accept": "*/*",
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "no-cors",
        "sec-fetch-dest": "script",
        "referer": referer,
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": identity.accept_language,
    }

    first_script_response = await session.get(script_url, headers)
    return base64.b64encode(first_script_response.text().encode("utf-8")).decode("ascii")


async def get_5s_first_flow(
    session: BrowserSession,
    first_flow_url: str,
    encode_payload: str,
    c_h: str,
    domain: str,
    domain_full: str,
) -> str:
    """Post step 2's payload and return the reply (``get_5s_first_flow``)."""
    # The service returns standard base64; the post carries the bytes it stands
    # for, and content-length counts those bytes.
    try:
        first_flow_request_body = base64.b64decode(encode_payload, validate=True)
    except ValueError as error:
        raise CloudflareError(f"the first flow payload is not base64: {error}") from None
    identity = session.identity
    headers = {
        "content-length": str(len(first_flow_request_body)),
        "sec-ch-ua-full-version-list": identity.sec_ch_ua_full_version_list,
        "sec-ch-ua-platform": '"Windows"',
        "sec-ch-ua": identity.sec_ch_ua,
        "sec-ch-ua-bitness": '"64"',
        "cf-chl-ra": "0",
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-model": '""',
        "sec-ch-ua-arch": '"x86"',
        "sec-ch-ua-full-version": identity.sec_ch_ua_full_version,
        "user-agent": identity.user_agent,
        "content-type": "application/octet-stream",
        "cf-chl": c_h,
        "sec-ch-ua-platform-version": identity.sec_ch_ua_platform_version,
        "accept": "*/*",
        "origin": domain,
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
        "referer": domain_full,
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": identity.accept_language,
        # Where the jar's cookies go: lkrequest merges them into this explicit,
        # empty Cookie header.
        "cookie": "",
        "priority": "u=1, i",
    }

    first_flow_response = await session.post(first_flow_url, headers, first_flow_request_body)
    return first_flow_response.text()


async def get_turnstile_page(session: BrowserSession, turn_page_url: str, referer: str) -> str:
    """Load a Turnstile page and return it as base64 (``get_turnstile_page``)."""
    identity = session.identity
    headers = {
        "sec-ch-ua": identity.sec_ch_ua,
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "upgrade-insecure-requests": "1",
        "user-agent": identity.user_agent,
        "accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,image/jxl,image/avif,"
            "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
        ),
        "sec-fetch-site": "cross-site",
        "sec-fetch-mode": "navigate",
        "sec-fetch-user": "?1",
        "sec-fetch-dest": "iframe",
        "sec-fetch-storage-access": "active",
        "referer": referer,
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": identity.accept_language,
        "priority": "u=0, i",
    }

    turnstile_page_response = await session.get(turn_page_url, headers)
    return base64.b64encode(turnstile_page_response.text().encode("utf-8")).decode("ascii")


async def get_turnstile_first_flow(
    session: BrowserSession,
    second_flow_url: str,
    encode_payload: str,
    turnstile_ch: str,
    refer: str,
) -> str:
    """Post step 4's payload and return the reply (``get_turnstile_first_flow``)."""
    # It goes out as the bytes its base64 stands for, as the 5-second first one does.
    try:
        turnstile_flow_request_body = base64.b64decode(encode_payload, validate=True)
    except ValueError as error:
        raise CloudflareError(f"the Turnstile first flow payload is not base64: {error}") from None
    identity = session.identity
    headers = {
        "content-length": str(len(turnstile_flow_request_body)),
        "sec-ch-ua-platform": '"Windows"',
        "user-agent": identity.user_agent,
        "sec-ch-ua": identity.sec_ch_ua,
        "content-type": "application/octet-stream",
        "cf-chl": turnstile_ch,
        "cf-chl-ra": "0",
        "sec-ch-ua-mobile": "?0",
        "accept": "*/*",
        "origin": "https://challenges.cloudflare.com",
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
        "sec-fetch-storage-access": "active",
        "referer": refer,
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": identity.accept_language,
        "cookie": "",
        "priority": "u=1, i",
    }

    turnstile_flow_response = await session.post(
        second_flow_url, headers, turnstile_flow_request_body
    )
    return turnstile_flow_response.text()


async def get_status(session: BrowserSession, status_url: str) -> str:
    """Probe ``status_url`` and return its ``cf-chl-request-receipt`` header (``get_status``).

    The header is empty when absent. A failed request, or a status of 0 (the
    proxy failed), is sent once more; a second one ends the run.
    """
    identity = session.identity
    headers = {
        "cache-control": "max-age=0",
        "user-agent": identity.user_agent,
        "accept": "*/*",
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": identity.accept_language,
        "priority": "u=1, i",
    }

    for attempt in range(2):
        try:
            status_response = await session.get(status_url, headers)
        except CloudflareBrowserRequestError as error:
            if attempt == 0:
                logger.debug("retrying a failed cloudflare probe: %s", error)
                continue
            raise
        if status_response.status_code == 0:
            logger.debug("the status probe answered status 0: %s", status_response.text())
            continue
        receipt = status_response.headers.get("cf-chl-request-receipt")
        return "" if receipt is None else receipt
    # Both attempts answered status 0.
    raise CloudflareBrowserRequestError(f"GET {status_url} failed: proxy error (status 0)")


async def get_png(session: BrowserSession, png_url: str, referer: str) -> PngResponse:
    """Fetch the probe image, and read its ``Server-Timing`` ``desc`` (``get_png``).

    A failed request is sent once more; a status of 0 is not checked. An empty
    body, or one that is not a PNG, ends the run.
    """
    identity = session.identity
    headers = {
        "sec-ch-ua-platform": '"Windows"',
        "user-agent": identity.user_agent,
        "sec-ch-ua": identity.sec_ch_ua,
        "sec-ch-ua-mobile": "?0",
        "accept": "image/jxl,image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "no-cors",
        "sec-fetch-dest": "image",
        "sec-fetch-storage-access": "active",
        "referer": referer,
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": identity.accept_language,
        "priority": "i",
    }

    for attempt in range(2):
        try:
            png_response = await session.get(png_url, headers)
        except CloudflareBrowserRequestError as error:
            if attempt == 0:
                logger.debug("retrying a failed cloudflare probe: %s", error)
                continue
            raise
        break
    else:
        # Not reached: the last attempt breaks or raises. This tells type
        # checkers that png_response is set from here on.
        raise AssertionError

    png_bytes = png_response.content
    if not png_bytes:
        raise CloudflareError("the probe image is empty")
    content_type = (png_response.headers.get("content-type") or "").split(";", 1)[0]
    png_content_type = content_type.strip().lower()
    if png_content_type != "image/png":
        raise CloudflareError(f"the probe image is {png_content_type!r}, not a PNG")

    server_timing = png_response.headers.get("server-timing")
    server_timing_match = _SERVER_TIMING_DESC.search(server_timing or "")
    server_timing_desc = server_timing_match.group(1) if server_timing_match else ""
    return PngResponse(base64.b64encode(png_bytes).decode("ascii"), server_timing_desc)


# get_iframe_token is not ported: the reference flow never calls it.


async def get_ok_token(session: BrowserSession, token_url: str) -> str:
    """Probe ``token_url`` and return its ``cf-chl-peek`` header (``get_ok_token``).

    A failed request or a missing header gives an empty string, and the flow
    goes on without it.
    """
    identity = session.identity
    headers = {
        "pragma": "no-cache",
        "cache-control": "no-cache",
        "sec-ch-ua-platform": '"Windows"',
        "user-agent": identity.user_agent,
        "sec-ch-ua": identity.sec_ch_ua,
        "sec-ch-ua-mobile": "?0",
        "accept": "*/*",
        "origin": "https://challenges.cloudflare.com",
        "sec-fetch-site": "same-site",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": identity.accept_language,
        "priority": "u=1, i",
    }
    try:
        token_response = await session.get(token_url, headers)
    except CloudflareBrowserRequestError as error:
        logger.debug("the token probe failed, going on without its token: %s", error)
        return ""

    peek_token = token_response.headers.get("cf-chl-peek")
    if peek_token is None:
        logger.debug(
            "the token probe has no cf-chl-peek header, status %d", token_response.status_code
        )
        return ""
    return peek_token.strip()


async def post_big_array_payload(
    session: BrowserSession,
    big_array_url: str,
    encode_payload: str,
    turnstile_ch: str,
    referer: str,
) -> str:
    """Post step 6's payload and return the reply (``post_big_array_payload``).

    Unlike the other Turnstile posts, this one carries no Cookie header, as in
    the reference flow.
    """
    # Base64 is only how the service hands it over; the post carries the bytes.
    try:
        big_array_request_body = base64.b64decode(encode_payload, validate=True)
    except ValueError as error:
        raise CloudflareError(f"the big-array payload is not base64: {error}") from None
    identity = session.identity
    headers = {
        "content-length": str(len(big_array_request_body)),
        "sec-ch-ua-platform": '"Windows"',
        "user-agent": identity.user_agent,
        "sec-ch-ua": identity.sec_ch_ua,
        "content-type": "application/octet-stream",
        "cf-chl": turnstile_ch,
        "cf-chl-ra": "0",
        "sec-ch-ua-mobile": "?0",
        "accept": "*/*",
        "origin": "https://challenges.cloudflare.com",
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
        "sec-fetch-storage-access": "active",
        "referer": referer,
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": identity.accept_language,
        "priority": "u=1, i",
    }

    big_array_response = await session.post(big_array_url, headers, big_array_request_body)
    return big_array_response.text()


async def post_click_array_payload(
    session: BrowserSession,
    click_array_url: str,
    click_encode_payload: str,
    turnstile_ch: str,
    referer: str,
) -> str:
    """Post step 7's payload and return the reply (``post_click_array_payload``)."""
    # Step 7 has already encoded it; the post carries the bytes, not the base64 text.
    try:
        click_array_request_body = base64.b64decode(click_encode_payload, validate=True)
    except ValueError as error:
        raise CloudflareError(f"the click payload is not base64: {error}") from None
    identity = session.identity
    headers = {
        "content-length": str(len(click_array_request_body)),
        "sec-ch-ua-platform": '"Windows"',
        "user-agent": identity.user_agent,
        "sec-ch-ua": identity.sec_ch_ua,
        "content-type": "application/octet-stream",
        "cf-chl": turnstile_ch,
        "cf-chl-ra": "0",
        "sec-ch-ua-mobile": "?0",
        "accept": "*/*",
        "origin": "https://challenges.cloudflare.com",
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
        "sec-fetch-storage-access": "active",
        "referer": referer,
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": identity.accept_language,
        "cookie": "",
        "priority": "u=1, i",
    }

    click_array_response = await session.post(click_array_url, headers, click_array_request_body)
    return click_array_response.text()


async def post_small_array_payload(
    session: BrowserSession,
    first_flow_url: str,
    small_encode_payload: str,
    c_h: str,
    domain: str,
    domain_full: str,
) -> str:
    """Post step 8's payload and return the reply (``post_small_array_payload``)."""
    # Step 8 has put the final token in and encoded it; the post carries the bytes.
    try:
        small_array_request_body = base64.b64decode(small_encode_payload, validate=True)
    except ValueError as error:
        raise CloudflareError(f"the small-array payload is not base64: {error}") from None
    identity = session.identity
    headers = {
        "content-length": str(len(small_array_request_body)),
        "sec-ch-ua-full-version-list": identity.sec_ch_ua_full_version_list,
        "sec-ch-ua-platform": '"Windows"',
        "sec-ch-ua": identity.sec_ch_ua,
        "sec-ch-ua-bitness": '"64"',
        "cf-chl-ra": "0",
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-model": '""',
        "sec-ch-ua-arch": '"x86"',
        "sec-ch-ua-full-version": identity.sec_ch_ua_full_version,
        "user-agent": identity.user_agent,
        "content-type": "application/octet-stream",
        "cf-chl": c_h,
        "sec-ch-ua-platform-version": identity.sec_ch_ua_platform_version,
        "accept": "*/*",
        "origin": domain,
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
        "referer": domain_full,
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": identity.accept_language,
        "cookie": "",
        "priority": "u=1, i",
    }

    small_array_response = await session.post(first_flow_url, headers, small_array_request_body)
    return small_array_response.text()


async def send_hash(
    session: BrowserSession, domain_full: str, send_data: str, domain: str, c_upmd_tk: str
) -> tuple[dict[str, str] | None, str]:
    """Post the final form back to the page (``send_hash``).

    The form goes as a document navigation, with the challenge token of
    ``cUPMDTk`` in its referer. Returns the session's cookies for the page and
    the response body: for a redirect, its headers as a JSON object; for a body
    that is still zstd, the text it decompresses to. When the page answers with
    a precursor challenge, the cookies are ``None`` and the body is that
    challenge page, for one more round.
    """
    token_match = _CHALLENGE_TOKEN.search(c_upmd_tk)
    if token_match is None:
        raise page_error("cUPMDTk holds no challenge token")
    challenge_token = token_match.group()
    if challenge_token == "__cf_chl_tk=":
        raise page_error("the challenge token in cUPMDTk is empty")

    try:
        referer_parts = urlsplit(domain_full)
        referer = referer_parts._replace(path=referer_parts.path or "/", fragment="").geturl()
    except ValueError as error:
        raise CloudflareError(
            f"the page address {domain_full!r} is not a valid URL: {error}"
        ) from None
    # Joined with "&" once the address holds a "=", and with "?" otherwise.
    referer += ("&" if "=" in referer else "?") + challenge_token

    identity = session.identity
    hash_request_body = send_data.encode("utf-8")
    headers = {
        "content-length": str(len(hash_request_body)),
        "cache-control": "max-age=0",
        "sec-ch-ua": identity.sec_ch_ua,
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-full-version": identity.sec_ch_ua_full_version,
        "sec-ch-ua-arch": '"x86"',
        "sec-ch-ua-platform": '"Windows"',
        "sec-ch-ua-platform-version": identity.sec_ch_ua_platform_version,
        "sec-ch-ua-model": '""',
        "sec-ch-ua-bitness": '"64"',
        "sec-ch-ua-full-version-list": identity.sec_ch_ua_full_version_list,
        "origin": domain,
        "content-type": "application/x-www-form-urlencoded",
        "upgrade-insecure-requests": "1",
        "user-agent": identity.user_agent,
        "accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,"
            "image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
        ),
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "navigate",
        "sec-fetch-user": "?1",
        "sec-fetch-dest": "document",
        "referer": referer,
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": identity.accept_language,
        "cookie": "",
        "priority": "u=0, i",
    }

    hash_response = await session.post(domain_full, headers, hash_request_body)

    if hash_response.status_code == 403:
        hash_response_text = hash_response.text()
        # The challenge page came back: the form was not accepted.
        if "Just a moment..." in hash_response_text:
            if "precursor_interstitial" in hash_response_text:
                return None, hash_response_text
            raise CloudflareError(
                "the 5-second challenge was not cleared: "
                "the submission came back as the challenge page"
            )

    if hash_response.status_code == 302:
        response_body = json.dumps(
            hash_response.headers.to_dict(), ensure_ascii=False, separators=(",", ":")
        )
    else:
        # lkrequest has already decompressed a body that Content-Encoding
        # declares, so this only decodes one the server compressed with zstd
        # without saying so. Any other body is not zstd, and is read as text.
        try:
            with zstandard.ZstdDecompressor().stream_reader(
                hash_response.content, read_across_frames=True
            ) as zstd_reader:
                decoded_hash_body = zstd_reader.read()
        except zstandard.ZstdError:
            response_body = hash_response.text()
        else:
            try:
                response_body = (
                    decoded_hash_body.decode("utf-8") if decoded_hash_body else hash_response.text()
                )
            except UnicodeDecodeError as error:
                raise CloudflareError(
                    f"the response to the final form is zstd, but not UTF-8: {error}"
                ) from None

    return session.cookies(domain_full), response_body


async def solve_normal_challenge(
    solver: SyncSolver,
    session: BrowserSession,
    page: str,
    domain_full: str,
    domain: str,
    get_support_ua_version: Refresh,
) -> CloudflareClearance:
    """Clear a challenge page (``solve_normal_challenge``).

    A round, in order:

    1. Read ``window._cf_chl_opt`` and the addresses the page holds
       (``scrape_5s_first_page``).
    2. Load the challenge script; step 2 reads it (``get_5s_script``).
    3. Post step 2's payload; step 3 reads the reply (``get_5s_first_flow``).
       When step 3 names no Turnstile page, step 8 runs on its own. When it
       names one, steps 4 to 8 work through it as for a standalone Turnstile,
       with waits before steps 7 and 8 that count from the start of the round.
    4. Post step 8's payload; step 9 reads the reply and builds the final form
       (``post_small_array_payload``).
    5. Post the form back to the page (``send_hash``). The session then holds
       the clearance cookies, unless the page answers with a precursor
       challenge: then a second round runs on that page, and a second
       precursor challenge ends the run.

    When step 2 refuses the browser, ``get_support_ua_version`` asks step 1
    for a new one before the error is raised, as the reference flow does.
    """
    current_page = page
    for challenge_round in range(2):
        total_started = monotonic()
        main_body = scrape_5s_first_page(current_page, domain_full)
        script_url = f"{domain}{main_body.url}"

        first_script_text = await get_5s_script(
            session, script_url, main_body.concat_history_replace_state
        )
        try:
            script_5s_solution = await post_to_ez(
                solver,
                CloudflareTask(
                    step=CloudflareStep.FIRST_SCRIPT,
                    sec_ch_ua_full_version=session.identity.sec_ch_ua_full_version,
                    website_url=domain_full,
                    first_script_text=first_script_text,
                    main_body=main_body,
                ),
            )
        except ApiError as error:
            if error.error_code == "Cloudflare_UA_NOT_SUPPORTED":
                await get_support_ua_version()
            raise

        script_5s = FirstScriptResponse(
            payload=required(script_5s_solution.payload, 2, "payload"),
            first_flow_url=required(script_5s_solution.first_flow_url, 2, "first_flow_url"),
            encode_payload=required(script_5s_solution.encode_payload, 2, "encodePayload"),
        )

        first_flow_5s = await get_5s_first_flow(
            session,
            script_5s.first_flow_url,
            script_5s.encode_payload,
            main_body.c_h,
            domain,
            domain_full,
        )

        first_flow_solution = await post_to_ez(
            solver,
            CloudflareTask(
                step=CloudflareStep.FIRST_FLOW,
                first_flow_5s=first_flow_5s,
                website_url=domain_full,
                script_5s_payload=script_5s.payload,
                script_5s_first_flow_url=script_5s.first_flow_url,
                main_body=main_body,
            ),
        )

        first_flow_data_5s = FirstFlowResponse(
            payload=required(first_flow_solution.payload, 3, "payload"),
            turn_page_url=required(first_flow_solution.turn_page_url, 3, "turnPageUrl"),
        )

        if first_flow_data_5s.turn_page_url == "":
            # The page embeds no Turnstile: step 8 runs on what steps 2 and 3 returned.
            small_encode_payload_solution = await post_to_ez(
                solver,
                CloudflareTask(
                    step=CloudflareStep.SMALL_FLOW,
                    first_flow_data_5s_payload=first_flow_data_5s.payload,
                    script_5s_payload=script_5s.payload,
                ),
            )
            small_encode_payload = required(
                small_encode_payload_solution.encode_payload, 8, "encodePayload"
            )
        else:
            turnstile_page = await get_turnstile_page(
                session, first_flow_data_5s.turn_page_url, domain_full
            )

            turnstile_script_solution = await post_to_ez(
                solver,
                CloudflareTask(
                    step=CloudflareStep.TURNSTILE_SCRIPT,
                    turnstile_page=turnstile_page,
                    website_url=domain_full,
                    first_flow_data_5s_payload=first_flow_data_5s.payload,
                    first_flow_data_5s_turn_page_url=first_flow_data_5s.turn_page_url,
                    main_body=main_body,
                ),
            )

            turnstile_script = CloudflareTurnstileScript(
                payload=required(turnstile_script_solution.payload, 4, "payload"),
                second_flow_url=required(
                    turnstile_script_solution.second_flow_url, 4, "second_flow_url"
                ),
                turnstile_ch=required(turnstile_script_solution.turnstile_ch, 4, "TurnstilecH"),
                encode_payload=required(
                    turnstile_script_solution.encode_payload, 4, "encodePayload"
                ),
            )

            turnstile_first_flow = await get_turnstile_first_flow(
                session,
                turnstile_script.second_flow_url,
                turnstile_script.encode_payload,
                turnstile_script.turnstile_ch,
                first_flow_data_5s.turn_page_url,
            )

            turnstile_first_flow_solution = await post_to_ez(
                solver,
                CloudflareTask(
                    step=CloudflareStep.TURNSTILE_FIRST_FLOW,
                    website_url=domain_full,
                    turnstile_first_flow=turnstile_first_flow,
                    first_flow_data_5s_turn_page_url=first_flow_data_5s.turn_page_url,
                    turnstile_script=turnstile_script,
                ),
            )

            turnstile_first_flow_data = TurnstileFirstFlowResponse(
                payload=required(turnstile_first_flow_solution.payload, 5, "payload"),
                token_url=required(turnstile_first_flow_solution.token_url, 5, "token_url"),
                status_url=required(turnstile_first_flow_solution.status_url, 5, "status_url"),
                png_url=required(turnstile_first_flow_solution.png_url, 5, "png_url"),
            )

            status = await get_status(session, turnstile_first_flow_data.status_url)
            png_response = await get_png(
                session, turnstile_first_flow_data.png_url, first_flow_data_5s.turn_page_url
            )

            ok_token = await get_ok_token(session, turnstile_first_flow_data.token_url)

            big_array_payload_solution = await post_to_ez(
                solver,
                CloudflareTask(
                    step=CloudflareStep.BIG_ARRAY_PAYLOAD,
                    turnstile_first_flow_data_payload=turnstile_first_flow_data.payload,
                    png_base64=png_response.png_base64,
                    server_timing_desc=png_response.server_timing_desc,
                    ok_token=ok_token,
                    status=status,
                    turnstile_script_payload=turnstile_script.payload,
                ),
            )

            big_array_payload = BigArrayPayloadResponse(
                payload=required(big_array_payload_solution.payload, 6, "payload"),
                encode_payload=required(
                    big_array_payload_solution.encode_payload, 6, "encodePayload"
                ),
            )

            big_array_response = await post_big_array_payload(
                session,
                turnstile_script.second_flow_url,
                big_array_payload.encode_payload,
                turnstile_script.turnstile_ch,
                first_flow_data_5s.turn_page_url,
            )

            # A reply of at least 12000 characters asks for a click (step 7).
            is_click = len(big_array_response) >= 12000
            if is_click:
                logger.debug("the big-array reply asks for a click")
                await asyncio.sleep(random.randint(900, 1000) / 1000)
                click_encode_payload_solution = await post_to_ez(
                    solver,
                    CloudflareTask(
                        step=CloudflareStep.CLICK_PAYLOAD,
                        big_array_response=big_array_response,
                        big_array_payload=big_array_payload.payload,
                        first_flow_data_5s_turn_page_url=first_flow_data_5s.turn_page_url,
                        turnstile_script=turnstile_script,
                    ),
                )

                click_encode_payload = required(
                    click_encode_payload_solution.encode_payload, 7, "encodePayload"
                )

                click_array_response = await post_click_array_payload(
                    session,
                    turnstile_script.second_flow_url,
                    click_encode_payload,
                    turnstile_script.turnstile_ch,
                    first_flow_data_5s.turn_page_url,
                )

                # The reply to the click payload stands in for the big-array one at step 8.
                big_array_response = click_array_response
                # Step 8 waits for 4 seconds from the start of the round to have passed.
                elapsed_ms = (monotonic() - total_started) * 1000
                if elapsed_ms < 4000:
                    await asyncio.sleep((4000 - elapsed_ms) / 1000)
            else:
                # Step 8 waits for 3 seconds from the start of the round to have
                # passed, and 30 to 50 milliseconds more.
                elapsed_ms = (monotonic() - total_started) * 1000
                if elapsed_ms < 3000:
                    await asyncio.sleep((3000 - elapsed_ms) / 1000)
                await asyncio.sleep(random.randint(30, 50) / 1000)

            small_encode_payload_solution = await post_to_ez(
                solver,
                CloudflareTask(
                    step=CloudflareStep.SMALL_FLOW,
                    small_flow=big_array_response,
                    first_flow_data_5s_payload=first_flow_data_5s.payload,
                    script_5s_payload=script_5s.payload,
                    turnstile_script_payload=turnstile_script.payload,
                    big_array_payload=big_array_payload.payload,
                    is_click=is_click,
                ),
            )

            small_encode_payload = required(
                small_encode_payload_solution.encode_payload, 8, "encodePayload"
            )

        small_array_response = await post_small_array_payload(
            session,
            script_5s.first_flow_url,
            small_encode_payload,
            main_body.c_h,
            domain,
            domain_full,
        )

        send_data_solution = await post_to_ez(
            solver,
            CloudflareTask(
                step=CloudflareStep.FINAL_SUBMIT,
                small_array_response=small_array_response,
                script_5s_payload=script_5s.payload,
                main_body=main_body,
            ),
        )

        send_data = required(send_data_solution.encode_payload, 9, "encodePayload")

        cookie, response_body = await send_hash(
            session, domain_full, send_data, domain, main_body.c_upmd_tk
        )

        if cookie is not None:
            return CloudflareClearance(cookies=cookie, body=response_body, browser=session.identity)
        if response_body:
            if challenge_round == 0:
                logger.info("the challenge page came back as a precursor challenge; solving it too")
                current_page = response_body
                continue
            raise CloudflareError(
                "the 5-second challenge was not cleared: the precursor challenge came back again"
            )
        raise CloudflareError("the 5-second challenge was not cleared")
    raise CloudflareError(
        "the 5-second challenge was not cleared: the precursor challenge came back again"
    )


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

    This is the reference flow's ``solve_turnstile``. See
    :meth:`ezcapsolver.AsyncEzCapSolverClient.solve_cloudflare_turnstile_challenge`.
    """
    kept = await _kept_browser(solver, versions)
    browser = BrowserSession(session, kept.value)
    version = await _kept_turnstile_version(solver, versions)
    get_support_version = partial(_renew_turnstile_version, solver, versions, version)
    token = await solve_turnstile_challenge(
        solver,
        browser,
        website_url,
        website_key,
        action,
        cdata,
        version.value,
        get_support_version,
    )
    logger.info("cloudflare turnstile token issued")
    return CloudflareTurnstileToken(token=token, browser=kept.value)


async def solve_turnstile_challenge(
    solver: SyncSolver,
    session: BrowserSession,
    website_url: str,
    website_key: str,
    action: str,
    cdata: str,
    now_version: str,
    get_support_version: Refresh,
) -> str:
    """Work through a standalone widget at ``now_version`` and return its token.

    This is ``solve_turnstile_challenge``. In order:

    1. Load the Turnstile page; step 4 reads it (``get_turnstile_page``).
    2. Post step 4's payload; step 5 reads the reply and names three probe
       addresses (``get_turnstile_first_flow``).
    3. Probe the three addresses; step 6 builds the big-array payload from what
       they return (``get_status``, ``get_png``, ``get_ok_token``).
    4. Post the big-array payload (``post_big_array_payload``). A reply of at
       least 12000 characters asks for a click: a second later, step 7 builds
       the click payload, and the reply to posting it replaces the first one
       (``post_click_array_payload``).
    5. Step 8 reads the reply and returns the token.

    When step 4 refuses the Turnstile version, ``get_support_version`` asks
    step 10 for a new one before the error is raised, as the reference flow
    does.
    """
    domain_full = fix_url_path(website_url)
    turnstile_random_value = gen_turnstile_random_value()
    turnstile_url = (
        f"https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/{now_version}"
        f"/turnstile/f/av0/rch/{turnstile_random_value}/{website_key}"
        "/light/fbE/new/normal?lang=auto"
    )

    turnstile_page = await get_turnstile_page(session, turnstile_url, domain_full)

    try:
        turnstile_script_solution = await post_to_ez(
            solver,
            CloudflareTask(
                step=CloudflareStep.TURNSTILE_SCRIPT,
                turnstile_page=turnstile_page,
                website_url=domain_full,
                first_flow_data_5s_turn_page_url=turnstile_url,
                action=action,
                cdata=cdata,
            ),
        )
    except ApiError as error:
        if error.error_code == "Cloudflare_TURNSTILE_VERSION_NOT_SUPPORTED":
            await get_support_version()
        raise

    turnstile_script = CloudflareTurnstileScript(
        payload=required(turnstile_script_solution.payload, 4, "payload"),
        second_flow_url=required(turnstile_script_solution.second_flow_url, 4, "second_flow_url"),
        turnstile_ch=required(turnstile_script_solution.turnstile_ch, 4, "TurnstilecH"),
        encode_payload=required(turnstile_script_solution.encode_payload, 4, "encodePayload"),
    )

    turnstile_first_flow = await get_turnstile_first_flow(
        session,
        turnstile_script.second_flow_url,
        turnstile_script.encode_payload,
        turnstile_script.turnstile_ch,
        turnstile_url,
    )

    turnstile_first_flow_solution = await post_to_ez(
        solver,
        CloudflareTask(
            step=CloudflareStep.TURNSTILE_FIRST_FLOW,
            website_url=domain_full,
            turnstile_first_flow=turnstile_first_flow,
            first_flow_data_5s_turn_page_url=turnstile_url,
            turnstile_script=turnstile_script,
        ),
    )

    turnstile_first_flow_data = TurnstileFirstFlowResponse(
        payload=required(turnstile_first_flow_solution.payload, 5, "payload"),
        token_url=required(turnstile_first_flow_solution.token_url, 5, "token_url"),
        status_url=required(turnstile_first_flow_solution.status_url, 5, "status_url"),
        png_url=required(turnstile_first_flow_solution.png_url, 5, "png_url"),
    )

    status = await get_status(session, turnstile_first_flow_data.status_url)
    png_response = await get_png(session, turnstile_first_flow_data.png_url, turnstile_url)

    ok_token = await get_ok_token(session, turnstile_first_flow_data.token_url)

    big_array_payload_solution = await post_to_ez(
        solver,
        CloudflareTask(
            step=CloudflareStep.BIG_ARRAY_PAYLOAD,
            turnstile_first_flow_data_payload=turnstile_first_flow_data.payload,
            png_base64=png_response.png_base64,
            server_timing_desc=png_response.server_timing_desc,
            ok_token=ok_token,
            status=status,
            turnstile_script_payload=turnstile_script.payload,
        ),
    )

    big_array_payload = BigArrayPayloadResponse(
        payload=required(big_array_payload_solution.payload, 6, "payload"),
        encode_payload=required(big_array_payload_solution.encode_payload, 6, "encodePayload"),
    )

    big_array_response = await post_big_array_payload(
        session,
        turnstile_script.second_flow_url,
        big_array_payload.encode_payload,
        turnstile_script.turnstile_ch,
        turnstile_url,
    )

    # A reply of at least 12000 characters asks for a click (step 7).
    is_click = len(big_array_response) >= 12000
    if is_click:
        logger.debug("the big-array reply asks for a click")
        await asyncio.sleep(1)
        click_encode_payload_solution = await post_to_ez(
            solver,
            CloudflareTask(
                step=CloudflareStep.CLICK_PAYLOAD,
                big_array_response=big_array_response,
                big_array_payload=big_array_payload.payload,
                first_flow_data_5s_turn_page_url=turnstile_url,
                turnstile_script=turnstile_script,
            ),
        )

        click_encode_payload = required(
            click_encode_payload_solution.encode_payload, 7, "encodePayload"
        )

        click_array_response = await post_click_array_payload(
            session,
            turnstile_script.second_flow_url,
            click_encode_payload,
            turnstile_script.turnstile_ch,
            turnstile_url,
        )

        # The reply to the click payload stands in for the big-array one at step 8.
        big_array_response = click_array_response

    token_solution = await post_to_ez(
        solver,
        CloudflareTask(
            step=CloudflareStep.SMALL_FLOW,
            small_flow=big_array_response,
            turnstile_script_payload=turnstile_script.payload,
            big_array_payload=big_array_payload.payload,
            is_click=is_click,
        ),
    )

    return required(token_solution.encode_payload, 8, "encodePayload")
