"""Telling the Cloudflare challenges apart, and reading what each one needs.

Every rule here follows the reference flow (``cf-demo/CloudFlare.py``), whose
function names the docstrings cite, so the same pages pass and fail. A challenge
page assigns its options as a JavaScript object literal; ``json5`` reads it
just as the reference flow does, stopping where the object ends.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass
from enum import Enum

import json5

from ...tasks import CloudflareMainBody
from .._errors import CloudflareError

#: Text only a challenge page carries.
CHALLENGE_MARKER = "cf_chl_rt_tk"
#: Text only a JSD or precursor page carries.
JSD_MARKER = "__CF$cv$params="
#: What tells a precursor page from a JSD one.
PRECURSOR_MARKER = "/scripts/precursor"
#: Where the JSD parameters object starts.
JSD_PARAMS_START = "window.__CF$cv$params={"
#: Options a challenge page must carry, each as a non-empty string.
REQUIRED_OPTIONS = (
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
    "mdrd",
)

# The assignment of the challenge page's options object.
_OPTIONS_START = re.compile(r"window\s*\.\s*_cf_chl_opt\s*=\s*")
# A single- or double-quoted JavaScript string literal, escapes and line
# continuations included.
_JS_STRING = (
    r"'(?:\\(?:\r\n|[\s\S])|[^'\\\r\n])*'"  # single-quoted
    r'|"(?:\\(?:\r\n|[\s\S])|[^"\\\r\n])*"'  # double-quoted
)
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
# The challenge token inside cUPMDTk.
_CHALLENGE_TOKEN = re.compile(r"__cf_chl_tk=[^\s&]*")
# What reading or re-encoding a literal of a hostile page can raise.
_UNREADABLE = (ValueError, OverflowError, RecursionError)


class PageKind(Enum):
    """Which Cloudflare challenge a page carries.

    The two JSD kinds are valued as the directory their script loads from.
    """

    #: The challenge page (managed).
    CHALLENGE = "five-second"
    #: The JSD challenge.
    JSD = "jsd"
    #: The JSD challenge in its precursor form.
    PRECURSOR = "precursor"
    #: No challenge these workflows handle.
    PLAIN = "plain"


@dataclass(frozen=True, slots=True)
class JsdParams:
    """The parameters of a JSD or precursor page, from ``window.__CF$cv$params``.

    Attributes:
        r: The ``r`` value, never empty.
        t: The ``t`` value; empty when the page leaves it out.
        api: Whether the object carries an ``api`` property.
    """

    r: str
    t: str
    api: bool


def classify(page: str) -> PageKind:
    """Tell which challenge a page carries, the challenge page first.

    The order is ``solve_cloudflare_challenge``'s.
    """
    if CHALLENGE_MARKER in page:
        return PageKind.CHALLENGE
    if JSD_MARKER in page:
        return PageKind.PRECURSOR if PRECURSOR_MARKER in page else PageKind.JSD
    return PageKind.PLAIN


def parse_challenge_page(page: str, origin: str) -> CloudflareMainBody:
    """Read a challenge page into the ``main_body`` the steps take.

    Mirrors ``scrape_5s_first_page``. ``origin`` is the page's
    ``scheme://host[:port]``; the history path is appended to it.
    """
    if CHALLENGE_MARKER not in page:
        raise _page_error("no 5-second challenge found")
    start = _OPTIONS_START.search(page)
    if start is None:
        raise _page_error("window._cf_chl_opt not found")
    script = page[start.end() :].split("</script>", 1)[0]
    try:
        options, error, end = json5.parse(script, consume_trailing=False)
    except _UNREADABLE as failure:
        raise _page_error(f"window._cf_chl_opt cannot be read: {failure}") from None
    if error or not isinstance(options, dict) or _EXPRESSION_SUFFIX.match(script, end):
        raise _page_error("window._cf_chl_opt is not a static object")
    for key in REQUIRED_OPTIONS:
        value = options.get(key)
        if not isinstance(value, str) or not value:
            raise _page_error(f"option {key} is missing or is not a non-empty string")

    url = _read_address(_SCRIPT_URL, script, end, "challenge script address")
    history = _read_address(_HISTORY, script, end, "history path")
    _, marker, token = history.partition("cf_chl_rt_tk=")
    if not marker or not token.split("&", 1)[0].split("#", 1)[0]:
        raise _page_error("the history path has no cf_chl_rt_tk token")

    try:
        # Non-ASCII goes out as \uXXXX escapes, json.dumps's default.
        compact = json.dumps(options, separators=(",", ":"), allow_nan=False)
    except _UNREADABLE as failure:
        raise _page_error(f"window._cf_chl_opt cannot be re-encoded: {failure}") from None
    return CloudflareMainBody(
        payload=base64.b64encode(compact.encode("utf-8")).decode("ascii"),
        url=url,
        c_h=options["cH"],
        c_upmd_tk=options["cUPMDTk"],
        concat_history_replace_state=f"{origin}{history}",
    )


def parse_jsd_params(page: str) -> JsdParams:
    """Read the JSD parameters exactly as ``scrawl_jsd_page`` does.

    It goes by fixed markers rather than a parser, so the same pages pass and
    fail.
    """
    _, marker, source = page.partition(JSD_PARAMS_START)
    params, closed, _ = source.partition("}")
    if not marker or not closed:
        raise _page_error("the __CF$cv$params assignment is missing")
    if not params.startswith("r:'"):
        raise _page_error("r of __CF$cv$params is missing or empty")
    r, r_quote, _ = params[3:].partition("'")
    if not r_quote or not r:
        raise _page_error("r of __CF$cv$params is missing or empty")
    t = ""
    _, t_marker, t_source = params.partition(",t:")
    if t_marker:
        if not t_source.startswith("'"):
            raise _page_error("t of __CF$cv$params must be a quoted string")
        t, t_quote, _ = t_source[1:].partition("'")
        if not t_quote:
            raise _page_error("t of __CF$cv$params must be a quoted string")
    return JsdParams(r=r, t=t, api=",api:" in params)


def challenge_token(c_upmd_tk: str) -> str:
    """Return the ``__cf_chl_tk=...`` pair inside ``cUPMDTk``, as ``send_hash`` reads it.

    The final challenge submission carries it in its referer.
    """
    found = _CHALLENGE_TOKEN.search(c_upmd_tk)
    if found is None:
        raise _page_error("cUPMDTk holds no challenge token")
    if found[0] == "__cf_chl_tk=":
        raise _page_error("the challenge token in cUPMDTk is empty")
    return found[0]


def _read_address(pattern: re.Pattern[str], script: str, start: int, what: str) -> str:
    """Decode the first string literal ``pattern`` captures after the options object.

    The search starts at ``start`` inside the whole script rather than in a
    slice, so a word boundary there still sees the text before it. The literal
    must be a path on the page's own origin; see :func:`_is_site_path`.
    """
    found = pattern.search(script, start)
    if found is None:
        raise _page_error(f"{what} not found")
    try:
        address, error, _ = json5.parse(found[1])
    except _UNREADABLE as failure:
        raise _page_error(f"{what} cannot be read: {failure}") from None
    if error or not isinstance(address, str) or not address:
        raise _page_error(f"{what} is empty or not a string")
    if not _is_site_path(address):
        raise _page_error(f"{what} is not a path on the site")
    return address


def _is_site_path(address: str) -> bool:
    r"""Whether a page literal is a path on the page's own origin.

    Both literals are appended to the origin as text, so they must start with a
    single ``/``. Anything else moves the address off the site: ``@host`` turns
    the origin into userinfo, ``.suffix`` or ``suffix`` extends its host, and
    ``:port`` changes its port. A leading ``//`` or ``/\`` would name another
    host to any URL resolver, such as a browser's.
    """
    return address.startswith("/") and not address.startswith(("//", "/\\"))


def _page_error(detail: str) -> CloudflareError:
    """Return the error about a page the flow cannot read."""
    return CloudflareError(f"challenge page: {detail}")
