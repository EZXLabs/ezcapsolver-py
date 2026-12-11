"""The Cloudflare challenge and Turnstile workflows in ezcapsolver.ext.

The parts that only read or build text — addresses, the challenge page, the
header sets — are tested on their own. Both workflows run end to end against a
fake browser session and a respx-mocked API, so nothing touches the network.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from dataclasses import dataclass
from typing import Any

import httpx
import lkrequest
import pytest

from ezcapsolver import ApiError, AsyncEzCapSolverClient, EzCaptchaError
from ezcapsolver.ext import (
    CloudflareBrowser,
    CloudflareBrowserRequestError,
    CloudflareClearance,
    CloudflareError,
    CloudflareTurnstileToken,
)
from ezcapsolver.ext._cloudflare import workflow
from ezcapsolver.ext._cloudflare.address import (
    SiteAddress,
    random_segment,
    turnstile_page_url,
    with_path,
)
from ezcapsolver.ext._cloudflare.browser import HeaderSets
from ezcapsolver.ext._cloudflare.page import (
    JsdParams,
    PageKind,
    challenge_token,
    classify,
    parse_challenge_page,
    parse_jsd_params,
)
from ezcapsolver.ext._cloudflare.versions import Cached

from .conftest import CLIENT_KEY, SYNC_TASK_URL

UA_157 = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"
)
#: Step 1's answer.
IDENTITY = {
    "user_agent": UA_157,
    "sec_ch_ua": '"Chromium";v="157"',
    "sec_ch_ua_full_version": '"157.0.0.0"',
    "sec_ch_ua_full_version_list": '"Chromium";v="157.0.0.0"',
    "accept_language": "en-US,en;q=0.9",
    "sec_ch_ua_platform_version": '"15.0.0"',
}
BROWSER = CloudflareBrowser(**IDENTITY)

SITE = "https://example.com"
TARGET_URL = f"{SITE}/"
CHALLENGE_SCRIPT_PATH = "/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1?ray=ray123"
#: A challenge page, cut down to what the flow reads.
CHALLENGE_PAGE = (
    r"<html><head><title>Just a moment...</title></head><body><script>(function(){"
    r"window._cf_chl_opt = {cvId: '3',cZone: 'example.com',cType: 'managed',"
    r"cRay: 'ray123',cH: 'ch-value',cUPMDTk: "
    r'"\/?__cf_chl_tk=tk123"'
    r",cFPWv: 'b',cITimeS: '1733650000',cTplC: 0,fa: "
    r'"\/?__cf_chl_f_tk=fa123"'
    r",md: 'md-value',mdrd: 'mdrd-value'};"
    r"var cpo = document.createElement('script');"
    r"cpo.src = '/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1?ray=ray123';"
    r"history.replaceState(null, null, "
    r'"\/?__cf_chl_rt_tk=rt123"'
    r" + window._cf_chl_opt.cOgUHash);"
    r"document.getElementsByTagName('head')[0].appendChild(cpo);}());</script></body></html>"
)
#: The options object of CHALLENGE_PAGE as compact JSON, in source order.
OPTIONS_JSON = (
    '{"cvId":"3","cZone":"example.com","cType":"managed","cRay":"ray123","cH":"ch-value",'
    '"cUPMDTk":"/?__cf_chl_tk=tk123","cFPWv":"b","cITimeS":"1733650000","cTplC":0,'
    '"fa":"/?__cf_chl_f_tk=fa123","md":"md-value","mdrd":"mdrd-value"}'
)
#: The main_body steps 2, 3, 4 and 9 must receive for CHALLENGE_PAGE.
MAIN_BODY = {
    "payload": base64.b64encode(OPTIONS_JSON.encode()).decode(),
    "url": CHALLENGE_SCRIPT_PATH,
    "cH": "ch-value",
    "cUPMDTk": "/?__cf_chl_tk=tk123",
    "concat_historyReplaceState": f"{SITE}/?__cf_chl_rt_tk=rt123",
}

FLOW_1 = f"{SITE}/flow/1"
TURNSTILE_FRAME = "https://challenges.cloudflare.com/turnstile/frame"
FLOW_2 = "https://challenges.cloudflare.com/flow/2"
STATUS_URL = "https://challenges.cloudflare.com/status"
PNG_URL = "https://challenges.cloudflare.com/image.png"
TOKEN_URL = "https://challenges.cloudflare.com/token"
TURNSTILE_PAGE = "<html>turnstile</html>"
PNG = b"\x89PNG\r\n\x1a\nimage"
#: Step 4's answer, which steps 5 and 7 take back verbatim.
SCRIPT_ANSWER = {
    "payload": {"s": 4},
    "second_flow_url": FLOW_2,
    "TurnstilecH": "ts-ch",
    "encodePayload": "enc-4",
}


def b64(text: str | bytes) -> str:
    """Base64 of a text or bytes, as the service receives pages and images."""
    data = text.encode() if isinstance(text, str) else text
    return base64.b64encode(data).decode()


def task(step: int, **fields: Any) -> dict[str, Any]:
    """The JSON of a CloudFlareTaskProxyless step."""
    return {"type": "CloudFlareTaskProxyless", "step": step, **fields}


def header_names(headers: list[tuple[str, str]]) -> list[str]:
    """The header names, in the order they are sent."""
    return [name for name, _ in headers]


# --------------------------------------------------------------------------
# Addresses
# --------------------------------------------------------------------------


class TestAddress:
    @pytest.mark.parametrize(
        ("raw", "want"),
        [
            ("https://example.com", "https://example.com/"),
            ("https://example.com?x=1", "https://example.com/?x=1"),
            ("https://example.com#top", "https://example.com/#top"),
            ("https://example.com/a?b=1#f", "https://example.com/a?b=1#f"),
            ("not a url", "not a url"),
        ],
    )
    def test_an_address_without_a_path_gets_a_slash(self, raw, want):
        assert with_path(raw) == want

    @pytest.mark.parametrize(
        ("raw", "origin"),
        [
            ("https://Example.com:443/x", "https://example.com"),
            ("http://example.com:8080/", "http://example.com:8080"),
            ("https://bücher.example/", "https://xn--bcher-kva.example"),
            ("http://[::1]:8080/", "http://[::1]:8080"),
        ],
    )
    def test_the_origin_follows_the_browser_rules(self, raw, origin):
        assert SiteAddress.parse(raw, "target_url").origin == origin

    @pytest.mark.parametrize(
        "raw",
        [
            "ftp://example.com/",
            "not a url",
            "https://example.com:99999/",
            "https://a..b/",
            # urlsplit raises ValueError on these, which must not escape.
            "https://[::1/",
            "https://[example.com]/",
            "https://a\u2100b.com/",
        ],
    )
    def test_only_usable_http_addresses_are_accepted(self, raw):
        with pytest.raises(CloudflareError, match="target_url"):
            SiteAddress.parse(raw, "target_url")

    def test_the_submit_referer_carries_the_challenge_token(self):
        token = "__cf_chl_tk=tk"
        page = SiteAddress.parse("https://example.com/login#top", "target_url")
        assert page.submit_referer(token) == "https://example.com/login?__cf_chl_tk=tk"
        query = SiteAddress.parse("https://example.com/?a=1", "target_url")
        assert query.submit_referer(token) == "https://example.com/?a=1&__cf_chl_tk=tk"

    def test_a_turnstile_page_address_follows_the_template(self):
        assert turnstile_page_url("b", "ab12z", "0x4AAA") == (
            "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b/turnstile/f/av0"
            "/rch/ab12z/0x4AAA/light/fbE/new/normal?lang=auto"
        )

    def test_random_segments_are_five_lowercase_alphanumerics(self):
        segments = {random_segment() for _ in range(8)}
        for segment in segments:
            assert len(segment) == 5
            assert all(character.islower() or character.isdigit() for character in segment)
        assert len(segments) > 1


# --------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------


class TestPage:
    def test_pages_are_classified_by_their_markers(self):
        jsd = "<script>window.__CF$cv$params={r:'a'};</script>"
        precursor = f'{jsd}<script src="/cdn-cgi/challenge-platform/scripts/precursor/main.js">'
        assert classify(CHALLENGE_PAGE) is PageKind.CHALLENGE
        assert classify(jsd) is PageKind.JSD
        assert classify(precursor) is PageKind.PRECURSOR
        assert classify("<html>ok</html>") is PageKind.PLAIN
        # The challenge page marker wins when a page carries both.
        assert classify(CHALLENGE_PAGE + jsd) is PageKind.CHALLENGE

    def test_a_challenge_page_is_read_into_main_body(self):
        main_body = parse_challenge_page(CHALLENGE_PAGE, SITE)
        assert main_body.to_dict() == MAIN_BODY
        assert base64.b64decode(main_body.payload).decode() == OPTIONS_JSON

    def test_the_payload_escapes_non_ascii(self):
        page = CHALLENGE_PAGE.replace("cZone: 'example.com'", "cZone: 'bücher.example'")
        payload = base64.b64decode(parse_challenge_page(page, SITE).payload).decode()
        assert '"cZone":"b' + chr(92) + 'u00fccher.example"' in payload
        assert "ü" not in payload

    @pytest.mark.parametrize(
        ("old", "new", "reason"),
        [
            ("cH: 'ch-value',", "", "option cH"),
            ("mdrd: 'mdrd-value'};", "mdrd: 'mdrd-value'}.x;", "not a static object"),
            (r'"\/?__cf_chl_rt_tk=rt123"', r'"\/?__cf_chl_rt_tk="', "cf_chl_rt_tk token"),
            ("cpo.src = ", "cpo.href = ", "challenge script address not found"),
            ("window._cf_chl_opt = {", "window._cf_chl_opt = [{", "not a static object"),
        ],
    )
    def test_a_page_missing_what_the_flow_needs_is_rejected(self, old, new, reason):
        page = CHALLENGE_PAGE.replace(old, new)
        assert page != CHALLENGE_PAGE
        with pytest.raises(CloudflareError, match=reason):
            parse_challenge_page(page, SITE)

    @pytest.mark.parametrize(
        ("old", "new", "what"),
        [
            # Appended to the origin, these make it userinfo, extend its host or change its port.
            (CHALLENGE_SCRIPT_PATH, "@127.0.0.1:2379/version", "challenge script address"),
            (CHALLENGE_SCRIPT_PATH, ".attacker.example/x.js", "challenge script address"),
            (CHALLENGE_SCRIPT_PATH, "attacker.example/x.js", "challenge script address"),
            (CHALLENGE_SCRIPT_PATH, ":8443/x.js", "challenge script address"),
            # These name another host to a URL resolver.
            (CHALLENGE_SCRIPT_PATH, "//attacker.example/x.js", "challenge script address"),
            (CHALLENGE_SCRIPT_PATH, r"/\\attacker.example/x.js", "challenge script address"),
            (CHALLENGE_SCRIPT_PATH, "https://attacker.example/x.js", "challenge script address"),
            (r"\/?__cf_chl_rt_tk", r"@attacker.example\/?__cf_chl_rt_tk", "history path"),
            (r"\/?__cf_chl_rt_tk", r"\/\/attacker.example\/?__cf_chl_rt_tk", "history path"),
        ],
    )
    def test_a_literal_pointing_off_the_site_is_rejected(self, old, new, what):
        page = CHALLENGE_PAGE.replace(old, new)
        assert page != CHALLENGE_PAGE
        with pytest.raises(CloudflareError, match=f"{what} is not a path on the site"):
            parse_challenge_page(page, SITE)

    def test_jsd_params_are_read_like_the_reference(self):
        def page(params: str) -> str:
            return f"<script>window.__CF$cv$params={params};</script>"

        assert parse_jsd_params(page("{r:'ray1',t:'MTcz'}")) == JsdParams("ray1", "MTcz", False)
        assert parse_jsd_params(page("{r:'ray1',t:'x',api:true}")).api
        assert parse_jsd_params(page("{r:'ray1'}")).t == ""
        for broken in ("{t:'x'}", "{r:''}", "{r:'ray1',t:x}", "{r:'ray1',t:'x"):
            with pytest.raises(CloudflareError):
                parse_jsd_params(page(broken))
        with pytest.raises(CloudflareError):
            parse_jsd_params("<html>no params</html>")

    def test_the_challenge_token_comes_from_cupmdtk(self):
        assert challenge_token("/?__cf_chl_tk=tk123") == "__cf_chl_tk=tk123"
        assert challenge_token("/?a=1&__cf_chl_tk=tk123&b=2") == "__cf_chl_tk=tk123"
        for broken in ("/?__cf_chl_tk=", "/?x=1"):
            with pytest.raises(CloudflareError):
                challenge_token(broken)


# --------------------------------------------------------------------------
# Browser identity and headers
# --------------------------------------------------------------------------


class TestHeaders:
    def test_each_header_set_follows_the_reference_order(self):
        headers = HeaderSets(BROWSER)
        page = TARGET_URL
        cases = {
            "get_5s_script": (
                headers.challenge_script(page),
                "sec-ch-ua-full-version-list sec-ch-ua-platform sec-ch-ua sec-ch-ua-bitness "
                "sec-ch-ua-model sec-ch-ua-mobile sec-ch-ua-arch sec-ch-ua-full-version "
                "user-agent sec-ch-ua-platform-version accept sec-fetch-site sec-fetch-mode "
                "sec-fetch-dest referer accept-encoding accept-language",
            ),
            "get_5s_first_flow": (
                headers.challenge_flow("body", "ch", SITE, page),
                "content-length sec-ch-ua-full-version-list sec-ch-ua-platform sec-ch-ua "
                "sec-ch-ua-bitness cf-chl-ra sec-ch-ua-mobile sec-ch-ua-model sec-ch-ua-arch "
                "sec-ch-ua-full-version user-agent content-type cf-chl "
                "sec-ch-ua-platform-version accept origin sec-fetch-site sec-fetch-mode "
                "sec-fetch-dest referer accept-encoding accept-language cookie priority",
            ),
            "get_turnstile_page": (
                headers.turnstile_page(page),
                "sec-ch-ua sec-ch-ua-mobile sec-ch-ua-platform upgrade-insecure-requests "
                "user-agent accept sec-fetch-site sec-fetch-mode sec-fetch-user sec-fetch-dest "
                "sec-fetch-storage-access referer accept-encoding accept-language priority",
            ),
            "get_turnstile_first_flow": (
                headers.turnstile_flow("body", "ts-ch", page, cookie_slot=True),
                "content-length sec-ch-ua-platform user-agent sec-ch-ua content-type cf-chl "
                "cf-chl-ra sec-ch-ua-mobile accept origin sec-fetch-site sec-fetch-mode "
                "sec-fetch-dest sec-fetch-storage-access referer accept-encoding "
                "accept-language cookie priority",
            ),
            "post_big_array_payload": (
                headers.turnstile_flow("body", "ts-ch", page, cookie_slot=False),
                "content-length sec-ch-ua-platform user-agent sec-ch-ua content-type cf-chl "
                "cf-chl-ra sec-ch-ua-mobile accept origin sec-fetch-site sec-fetch-mode "
                "sec-fetch-dest sec-fetch-storage-access referer accept-encoding "
                "accept-language priority",
            ),
            "get_status": (
                headers.status_probe(),
                "cache-control user-agent accept sec-fetch-site sec-fetch-mode sec-fetch-dest "
                "accept-encoding accept-language priority",
            ),
            "get_png": (
                headers.image_probe(page),
                "sec-ch-ua-platform user-agent sec-ch-ua sec-ch-ua-mobile accept "
                "sec-fetch-site sec-fetch-mode sec-fetch-dest sec-fetch-storage-access "
                "referer accept-encoding accept-language priority",
            ),
            "get_ok_token": (
                headers.token_probe(),
                "pragma cache-control sec-ch-ua-platform user-agent sec-ch-ua "
                "sec-ch-ua-mobile accept origin sec-fetch-site sec-fetch-mode sec-fetch-dest "
                "accept-encoding accept-language priority",
            ),
            "send_hash": (
                headers.challenge_submit("md=1", SITE, page),
                "content-length cache-control sec-ch-ua sec-ch-ua-mobile "
                "sec-ch-ua-full-version sec-ch-ua-arch sec-ch-ua-platform "
                "sec-ch-ua-platform-version sec-ch-ua-model sec-ch-ua-bitness "
                "sec-ch-ua-full-version-list origin content-type upgrade-insecure-requests "
                "user-agent accept sec-fetch-site sec-fetch-mode sec-fetch-user sec-fetch-dest "
                "referer accept-encoding accept-language cookie priority",
            ),
            "scrawl_jsd_page": (
                headers.jsd_script(),
                "sec-ch-ua-platform user-agent sec-ch-ua sec-ch-ua-mobile accept "
                "sec-fetch-site sec-fetch-mode sec-fetch-dest accept-encoding accept-language",
            ),
            "solve_jsd": (
                headers.jsd_submit(SITE),
                "sec-ch-ua-platform user-agent sec-ch-ua content-type sec-ch-ua-mobile accept "
                "origin sec-fetch-site sec-fetch-mode sec-fetch-dest accept-encoding "
                "accept-language priority",
            ),
        }
        for reference, (sent, want) in cases.items():
            assert header_names(sent) == want.split(), reference

    def test_flow_posts_carry_the_challenge_header_and_body_length(self):
        headers = HeaderSets(BROWSER)
        flow = dict(headers.challenge_flow("abc", "ch", SITE, TARGET_URL))
        assert flow["content-length"] == "3"
        assert flow["cf-chl"] == "ch"
        assert flow["cookie"] == ""
        assert (flow["origin"], flow["referer"]) == (SITE, TARGET_URL)
        assert flow["sec-ch-ua-full-version-list"] == BROWSER.sec_ch_ua_full_version_list
        # The length counts bytes, as the encoded body does.
        assert dict(headers.challenge_flow("é", "ch", SITE, TARGET_URL))["content-length"] == "2"

        big_array = dict(headers.turnstile_flow("abcd", "ts-ch", TARGET_URL, cookie_slot=False))
        assert "cookie" not in big_array
        assert big_array["cf-chl"] == "ts-ch"
        assert big_array["origin"] == "https://challenges.cloudflare.com"
        assert big_array["user-agent"] == UA_157


class Fetches:
    """A fetch that counts its runs, yields once, and answers v1, v2, ... in turn."""

    def __init__(self) -> None:
        self.count = 0

    async def __call__(self) -> str:
        self.count += 1
        await asyncio.sleep(0)
        return f"v{self.count}"


async def failing() -> str:
    raise CloudflareError("the service is down")


class TestCached:
    async def test_concurrent_first_callers_share_one_fetch(self):
        cached: Cached[str] = Cached()
        fetch = Fetches()

        first, second = await asyncio.gather(cached.get(fetch), cached.get(fetch))
        assert first is second
        assert first.value == "v1"
        assert fetch.count == 1

    async def test_a_failed_fetch_keeps_nothing(self):
        cached: Cached[str] = Cached()

        with pytest.raises(CloudflareError):
            await cached.get(failing)
        assert (await cached.get(Fetches())).value == "v1"

    async def test_a_discarded_answer_is_fetched_again_once(self):
        cached: Cached[str] = Cached()
        fetch = Fetches()
        retired = await cached.get(fetch)

        cached.discard(retired)
        replacement = await cached.get(fetch)
        # A second run that met the retired answer too keeps the replacement.
        cached.discard(retired)
        assert await cached.get(fetch) is replacement
        assert replacement.value == "v2"
        assert fetch.count == 2

    async def test_a_replacement_equal_to_the_retired_answer_is_kept(self):
        # A Turnstile version is often one letter, and CPython shares one object
        # between equal single-character strings: only the box tells them apart.
        cached: Cached[str] = Cached()
        fetches = 0

        async def same_letter() -> str:
            nonlocal fetches
            fetches += 1
            return "b"

        retired = await cached.get(same_letter)
        cached.discard(retired)
        replacement = await cached.get(same_letter)
        cached.discard(retired)
        assert await cached.get(same_letter) is replacement
        assert fetches == 2


# --------------------------------------------------------------------------
# The workflows end to end
# --------------------------------------------------------------------------


class FakeResponse:
    """The part of an lkrequest response the workflows read."""

    def __init__(
        self, body: str | bytes = b"", *, status: int = 200, headers: dict[str, str] | None = None
    ) -> None:
        self.content = body.encode() if isinstance(body, str) else body
        self.status_code = status
        self.headers = headers or {}


@dataclass
class Sent:
    """One request the fake session received."""

    method: str
    url: str
    headers: list[tuple[str, str]]
    order: list[str]
    body: bytes | None


class FakeSession:
    """Serves canned responses by method, URL and body, and records every request.

    A route may hold a list, served one entry per request, and an entry may be
    an exception to raise.
    """

    def __init__(self) -> None:
        self.routes: dict[tuple[str, ...], Any] = {}
        self.requests: list[Sent] = []
        self.jar: list[tuple[str, str]] = []
        self.closed = False

    def serve(self, method: str, url: str, answer: Any, *, body: str | None = None) -> None:
        self.routes[(method, url) if body is None else (method, url, body)] = answer

    async def get(self, url: str, *, headers: Any, header_order: Any, **options: Any) -> Any:
        return self._answer("GET", url, headers, header_order, None)

    async def post(
        self, url: str, *, headers: Any, header_order: Any, body: bytes, **options: Any
    ) -> Any:
        return self._answer("POST", url, headers, header_order, body)

    def _answer(self, method: str, url: str, headers: Any, order: Any, body: bytes | None) -> Any:
        self.requests.append(Sent(method, url, list(headers), list(order), body))
        with_body = (method, url, body.decode()) if body is not None else None
        answer = self.routes[with_body if with_body in self.routes else (method, url)]
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def get_cookies(self, url: str) -> list[tuple[str, str]]:
        return self.jar

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> FakeSession:
    """A fake lkrequest session the test fills in, and no pauses."""
    monkeypatch.setattr(workflow, "random_segment", lambda: "abc12")
    monkeypatch.setattr(workflow, "CLICK_DELAY", 0)
    monkeypatch.setattr(workflow, "SMALL_FLOW_DELAY", 0)
    return FakeSession()


@dataclass(frozen=True)
class Refusal:
    """An error code the synchronous endpoint answers a step with."""

    code: str


def mock_api(respx_mock: Any, answers: dict[int, Any]) -> list[dict[str, Any]]:
    """Answer each step on the synchronous endpoint; return the tasks sent.

    A step may hold a list, served one entry per request, and an entry may be a
    refusal.
    """
    sent: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        task = json.loads(request.content)["task"]
        sent.append(task)
        answer = answers[task["step"]]
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, Refusal):
            refusal = {"errorId": 1, "errorCode": answer.code, "errorDescription": "not supported"}
            return httpx.Response(200, json=refusal)
        return httpx.Response(200, json={"errorId": 0, "status": "ready", "solution": answer})

    respx_mock.post(SYNC_TASK_URL).mock(side_effect=respond)
    return sent


def serve_turnstile(session: FakeSession, frame: str, big_array_reply: str) -> None:
    """The Cloudflare side of steps 4 to 8: the frame, the flow posts and the probes."""
    session.serve("GET", frame, FakeResponse(TURNSTILE_PAGE))
    session.serve("POST", FLOW_2, FakeResponse("turnstile-flow-reply"), body="enc-4")
    session.serve("GET", STATUS_URL, FakeResponse())
    session.serve("GET", PNG_URL, FakeResponse(PNG, headers={"content-type": "image/png"}))
    session.serve("GET", TOKEN_URL, FakeResponse(headers={"cf-chl-peek": " peek-token "}))
    session.serve("POST", FLOW_2, FakeResponse(big_array_reply), body="enc-6")
    session.serve("POST", FLOW_2, FakeResponse("click-reply"), body="enc-7")


def turnstile_answers(step_8: str) -> dict[int, dict[str, Any]]:
    """The answers of steps 4 to 8, step 8 returning ``step_8``."""
    return {
        4: SCRIPT_ANSWER,
        5: {
            "payload": {"s": 5},
            "token_url": TOKEN_URL,
            "status_url": STATUS_URL,
            "socket": True,
            "png_url": PNG_URL,
        },
        6: {"payload": {"s": 6}, "encodePayload": "enc-6"},
        7: {"encodePayload": "enc-7"},
        8: {"encodePayload": step_8},
    }


def serve_challenge(session: FakeSession, verdict: FakeResponse) -> None:
    """Every Cloudflare endpoint one challenge-page run touches, after the page itself."""
    session.serve("GET", f"{SITE}{CHALLENGE_SCRIPT_PATH}", FakeResponse("challenge-script"))
    session.serve("POST", FLOW_1, FakeResponse("first-flow-reply"), body="enc-2")
    serve_turnstile(session, TURNSTILE_FRAME, "big-array-reply")
    session.serve("POST", FLOW_1, FakeResponse("small-array-reply"), body="enc-8")
    session.serve("POST", TARGET_URL, verdict, body="md=form")


#: The answers of every step one challenge-page run takes.
CHALLENGE_ANSWERS = {
    1: IDENTITY,
    2: {"payload": {"s": 2}, "first_flow_url": FLOW_1, "encodePayload": "enc-2"},
    3: {"payload": {"s": 3}, "turnPageUrl": TURNSTILE_FRAME},
    **turnstile_answers("enc-8"),
    9: {"encodePayload": "md=form"},
}


async def test_a_challenge_page_is_cleared(respx_mock, session):
    serve_challenge(session, FakeResponse("<html>welcome</html>"))
    session.jar = [("__cf_bm", "bm1"), ("cf_clearance", "cc1"), ("__cf_bm", "older")]
    sent = mock_api(respx_mock, CHALLENGE_ANSWERS)

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        clearance = await client.solve_cloudflare_challenge(session, SITE, CHALLENGE_PAGE)

    assert clearance == CloudflareClearance(
        cookies={"__cf_bm": "bm1", "cf_clearance": "cc1"},
        body="<html>welcome</html>",
        browser=BROWSER,
    )
    assert sent == [
        task(1),
        task(
            2,
            sec_ch_ua_full_version='"157.0.0.0"',
            websiteURL=TARGET_URL,
            first_script_text=b64("challenge-script"),
            main_body=MAIN_BODY,
        ),
        task(
            3,
            first_flow_5s="first-flow-reply",
            websiteURL=TARGET_URL,
            script_5s_payload={"s": 2},
            script_5s_first_flow_url=FLOW_1,
            main_body=MAIN_BODY,
        ),
        task(
            4,
            turnstile_page=b64(TURNSTILE_PAGE),
            websiteURL=TARGET_URL,
            first_flow_data_5s_turnPageUrl=TURNSTILE_FRAME,
            first_flow_data_5s_payload={"s": 3},
            main_body=MAIN_BODY,
        ),
        task(
            5,
            websiteURL=TARGET_URL,
            turnstile_first_flow="turnstile-flow-reply",
            first_flow_data_5s_turnPageUrl=TURNSTILE_FRAME,
            turnstile_script=SCRIPT_ANSWER,
        ),
        task(
            6,
            turnstile_first_flow_data_payload={"s": 5},
            png_base64=b64(PNG),
            ok_token="peek-token",
            status="status_200",
            turnstile_script_payload={"s": 4},
        ),
        task(
            8,
            small_flow="big-array-reply",
            is_click=False,
            turnstile_script_payload={"s": 4},
            big_array_payload={"s": 6},
            first_flow_data_5s_payload={"s": 3},
            script_5s_payload={"s": 2},
        ),
        task(
            9,
            small_array_response="small-array-reply",
            script_5s_payload={"s": 2},
            main_body=MAIN_BODY,
        ),
    ]
    assert [(request.method, request.url) for request in session.requests] == [
        ("GET", f"{SITE}{CHALLENGE_SCRIPT_PATH}"),
        ("POST", FLOW_1),
        ("GET", TURNSTILE_FRAME),
        ("POST", FLOW_2),
        ("GET", STATUS_URL),
        ("GET", PNG_URL),
        ("GET", TOKEN_URL),
        ("POST", FLOW_2),
        ("POST", FLOW_1),
        ("POST", TARGET_URL),
    ]
    # Every request names its own header order, so the preset cannot reorder it.
    for request in session.requests:
        assert request.order == header_names(request.headers), request.url
    submission = dict(session.requests[-1].headers)
    assert submission["referer"] == f"{TARGET_URL}?__cf_chl_tk=tk123"
    assert submission["cookie"] == ""
    assert not session.closed


async def test_a_submission_answered_with_a_redirect_leaves_no_body(respx_mock, session):
    serve_challenge(session, FakeResponse("moved", status=302, headers={"location": "/"}))
    session.jar = [("cf_clearance", "cc1")]
    mock_api(respx_mock, CHALLENGE_ANSWERS)

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        clearance = await client.solve_cloudflare_challenge(session, TARGET_URL, CHALLENGE_PAGE)

    assert clearance is not None
    assert clearance.body == ""
    assert clearance.cookies == {"cf_clearance": "cc1"}


async def test_a_rejected_submission_is_reported(respx_mock, session):
    serve_challenge(session, FakeResponse(CHALLENGE_PAGE, status=403))
    mock_api(respx_mock, CHALLENGE_ANSWERS)

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        with pytest.raises(CloudflareError, match="not cleared"):
            await client.solve_cloudflare_challenge(session, TARGET_URL, CHALLENGE_PAGE)
    assert not session.closed


async def test_a_failed_step_is_logged_with_its_number(respx_mock, session, caplog):
    caplog.set_level("WARNING", logger="ezcapsolver")
    serve_challenge(session, FakeResponse("<html>welcome</html>"))
    mock_api(respx_mock, {**CHALLENGE_ANSWERS, 5: Refusal("ERROR_SERVICE_UNAVAILABLE")})

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        with pytest.raises(ApiError, match="ERROR_SERVICE_UNAVAILABLE"):
            await client.solve_cloudflare_challenge(session, TARGET_URL, CHALLENGE_PAGE)

    # The error does not say which step it came from; the log does, once.
    assert [record.getMessage() for record in caplog.records] == [
        "cloudflare step 5 failed: ERROR_SERVICE_UNAVAILABLE: not supported (HTTP 200)"
    ]


@pytest.mark.parametrize("kind", ["jsd", "precursor"])
async def test_a_jsd_page_is_cleared(respx_mock, session, kind):
    page = (
        "<html><script>window.__CF$cv$params={r:'ray1',t:'MTcz'};</script>"
        f'<script src="/cdn-cgi/challenge-platform/scripts/{kind}/main.js"></script></html>'
    )
    main_js = f"{SITE}/cdn-cgi/challenge-platform/scripts/{kind}/main.js?ray=ray1"
    script_url = f"{SITE}/cdn-cgi/challenge-platform/h/b/scripts/{kind}/main.js"
    session.serve(
        "GET",
        main_js,
        FakeResponse(
            status=302,
            headers={"location": f"/cdn-cgi/challenge-platform/h/b/scripts/{kind}/main.js"},
        ),
    )
    session.serve("GET", script_url, FakeResponse("jsd-script"))
    session.serve("POST", f"{SITE}/finally", FakeResponse("ok"), body="jsd-submission")
    session.jar = [("cf_clearance", "jsd-clearance")]
    sent = mock_api(
        respx_mock,
        {1: IDENTITY, 11: {"finally_url": f"{SITE}/finally", "encodePayload": "jsd-submission"}},
    )

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        clearance = await client.solve_cloudflare_challenge(session, TARGET_URL, page)

    assert clearance == CloudflareClearance(
        cookies={"cf_clearance": "jsd-clearance"}, body="", browser=BROWSER
    )
    assert sent == [
        task(1),
        task(
            11,
            sec_ch_ua_full_version='"157.0.0.0"',
            jsd_page={
                "params_r": "ray1",
                "params_t": "MTcz",
                "params_api": False,
                "script_text": b64("jsd-script"),
            },
            websiteURL=TARGET_URL,
            is_precursor=kind == "precursor",
        ),
    ]
    assert [(request.method, request.url) for request in session.requests] == [
        ("GET", main_js),
        ("GET", script_url),
        ("POST", f"{SITE}/finally"),
    ]
    assert dict(session.requests[-1].headers)["origin"] == SITE


@pytest.mark.parametrize(
    ("redirect", "verdict", "reason"),
    [
        (FakeResponse("script"), FakeResponse("ok"), "answered 200 instead of a redirect"),
        (FakeResponse(status=302), FakeResponse("ok"), "redirect has no location"),
        (
            FakeResponse(status=302, headers={"location": "http://[::1"}),
            FakeResponse("ok"),
            "redirect 'http://\\[::1' is not a valid URL",
        ),
        (
            FakeResponse(status=302, headers={"location": "/next"}),
            FakeResponse("no", status=403),
            "rejected with status 403",
        ),
        # An absolute location on the site is followed as well.
        (
            FakeResponse(status=302, headers={"location": f"{SITE}/next"}),
            FakeResponse("no", status=403),
            "rejected with status 403",
        ),
    ],
)
async def test_a_jsd_run_that_goes_wrong_says_where(respx_mock, session, redirect, verdict, reason):
    page = "<html><script>window.__CF$cv$params={r:'ray1'};</script></html>"
    session.serve(
        "GET", f"{SITE}/cdn-cgi/challenge-platform/scripts/jsd/main.js?ray=ray1", redirect
    )
    session.serve("GET", f"{SITE}/next", FakeResponse("jsd-script"))
    session.serve("POST", f"{SITE}/finally", verdict, body="jsd-submission")
    mock_api(
        respx_mock,
        {1: IDENTITY, 11: {"finally_url": f"{SITE}/finally", "encodePayload": "jsd-submission"}},
    )

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        with pytest.raises(CloudflareError, match=reason):
            await client.solve_cloudflare_challenge(session, TARGET_URL, page)


async def test_a_challenge_page_aiming_its_script_off_the_site_sends_nothing(respx_mock, session):
    page = CHALLENGE_PAGE.replace(CHALLENGE_SCRIPT_PATH, "@127.0.0.1:2379/version")
    sent = mock_api(respx_mock, {1: IDENTITY})

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        with pytest.raises(CloudflareError, match="challenge script address is not a path"):
            await client.solve_cloudflare_challenge(session, TARGET_URL, page)

    assert session.requests == []
    assert [task["step"] for task in sent] == [1]


@pytest.mark.parametrize(
    "location",
    [
        "https://attacker.example/x.js",
        "//attacker.example/x.js",
        "https://example.com@127.0.0.1:2379/version",
        "https://example.com.attacker.example/x.js",
        "http://example.com/x.js",
        "https://example.com:8443/x.js",
    ],
)
async def test_a_jsd_script_redirect_off_the_site_is_not_followed(respx_mock, session, location):
    page = "<html><script>window.__CF$cv$params={r:'ray1'};</script></html>"
    main_js = f"{SITE}/cdn-cgi/challenge-platform/scripts/jsd/main.js?ray=ray1"
    session.serve("GET", main_js, FakeResponse(status=302, headers={"location": location}))
    sent = mock_api(respx_mock, {1: IDENTITY})

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        with pytest.raises(CloudflareError, match="redirects off the site's origin"):
            await client.solve_cloudflare_challenge(session, TARGET_URL, page)

    # The redirect is never requested, and step 11 never runs.
    assert [(request.method, request.url) for request in session.requests] == [("GET", main_js)]
    assert [task["step"] for task in sent] == [1]


async def test_a_page_without_a_challenge_costs_nothing(respx_mock, session):
    sent = mock_api(respx_mock, {1: IDENTITY})

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        assert (
            await client.solve_cloudflare_challenge(session, TARGET_URL, "<html>welcome</html>")
            is None
        )

    assert sent == []
    assert session.requests == []
    assert not session.closed


TURNSTILE_PAGE_URL = turnstile_page_url("b", "abc12", "0x4AAA")


async def test_a_second_turnstile_run_reuses_steps_1_and_10(respx_mock, session):
    serve_turnstile(session, TURNSTILE_PAGE_URL, "big-array-reply")
    sent = mock_api(respx_mock, {1: IDENTITY, 10: {"now_version": "b"}, **turnstile_answers("tok")})

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        for _ in range(2):
            assert (
                await client.solve_cloudflare_turnstile_challenge(
                    session, f"{SITE}/login", "0x4AAA"
                )
            ).token == "tok"

    assert [step["step"] for step in sent] == [1, 10, 4, 5, 6, 8, 4, 5, 6, 8]


async def test_a_retired_turnstile_version_is_replaced_and_the_widget_retried_once(
    respx_mock, session
):
    retired_page = turnstile_page_url("a", "abc12", "0x4AAA")
    session.serve("GET", retired_page, FakeResponse(TURNSTILE_PAGE))
    serve_turnstile(session, TURNSTILE_PAGE_URL, "big-array-reply")
    sent = mock_api(
        respx_mock,
        {
            1: IDENTITY,
            10: [{"now_version": "a"}, {"now_version": "b"}],
            **turnstile_answers("tok"),
            4: [Refusal("Cloudflare_TURNSTILE_VERSION_NOT_SUPPORTED"), SCRIPT_ANSWER],
        },
    )

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        token = await client.solve_cloudflare_turnstile_challenge(
            session, f"{SITE}/login", "0x4AAA"
        )

    assert token == CloudflareTurnstileToken(token="tok", browser=BROWSER)
    # The retry keeps the browser and asks only step 10 again.
    assert [step["step"] for step in sent] == [1, 10, 4, 10, 4, 5, 6, 8]
    assert sent[2]["first_flow_data_5s_turnPageUrl"] == retired_page
    assert sent[4]["first_flow_data_5s_turnPageUrl"] == TURNSTILE_PAGE_URL


async def test_a_turnstile_version_refused_on_the_retry_is_dropped_too(respx_mock, session):
    for version in ("a", "b"):
        page = turnstile_page_url(version, "abc12", "0x4AAA")
        session.serve("GET", page, FakeResponse(TURNSTILE_PAGE))
    fresh_page = turnstile_page_url("c", "abc12", "0x4AAA")
    serve_turnstile(session, fresh_page, "big-array-reply")
    retired = Refusal("Cloudflare_TURNSTILE_VERSION_NOT_SUPPORTED")
    sent = mock_api(
        respx_mock,
        {
            1: IDENTITY,
            10: [{"now_version": "a"}, {"now_version": "b"}, {"now_version": "c"}],
            **turnstile_answers("tok"),
            4: [retired, retired, SCRIPT_ANSWER],
        },
    )

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        with pytest.raises(ApiError, match="Cloudflare_TURNSTILE_VERSION_NOT_SUPPORTED"):
            await client.solve_cloudflare_turnstile_challenge(session, TARGET_URL, "0x4AAA")
        token = await client.solve_cloudflare_turnstile_challenge(session, TARGET_URL, "0x4AAA")

    assert token.token == "tok"
    # One retry, not a loop; and the next run starts from a new step 10.
    assert [step["step"] for step in sent] == [1, 10, 4, 10, 4, 10, 4, 5, 6, 8]
    assert sent[6]["first_flow_data_5s_turnPageUrl"] == fresh_page


async def test_a_retired_browser_in_a_turnstile_run_is_dropped_too(respx_mock, session):
    session.serve("GET", TURNSTILE_PAGE_URL, FakeResponse(TURNSTILE_PAGE))
    sent = mock_api(
        respx_mock,
        {
            1: [IDENTITY, IDENTITY_158],
            10: {"now_version": "b"},
            4: Refusal("Cloudflare_UA_NOT_SUPPORTED"),
        },
    )

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        with pytest.raises(ApiError) as excinfo:
            await client.solve_cloudflare_turnstile_challenge(session, f"{SITE}/login", "0x4AAA")
        assert excinfo.value.error_code == "Cloudflare_UA_NOT_SUPPORTED"
        # Not retried, and the Turnstile version stays kept...
        assert [step["step"] for step in sent] == [1, 10, 4]
        # ...but the browser is asked for again.
        assert (await client.cloudflare_browser()).user_agent == UA_158
    assert [step["step"] for step in sent] == [1, 10, 4, 1]


def record_waits(
    monkeypatch: pytest.MonkeyPatch, sent: list[dict[str, Any]]
) -> list[tuple[float, list[int]]]:
    """Note each wait with the steps sent before it, and skip the wait itself."""
    waits: list[tuple[float, list[int]]] = []

    async def recording_sleep(delay: float) -> None:
        waits.append((delay, [step["step"] for step in sent]))

    monkeypatch.setattr(workflow, "SMALL_FLOW_DELAY", 1.0)
    monkeypatch.setattr(workflow.asyncio, "sleep", recording_sleep)
    return waits


async def test_a_challenge_page_waits_before_step_8(respx_mock, session, monkeypatch):
    serve_challenge(session, FakeResponse("<html>welcome</html>"))
    sent = mock_api(respx_mock, CHALLENGE_ANSWERS)
    waits = record_waits(monkeypatch, sent)

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        await client.solve_cloudflare_challenge(session, SITE, CHALLENGE_PAGE)

    # After step 6 and right before step 8.
    assert waits == [(1.0, [1, 2, 3, 4, 5, 6])]
    assert [step["step"] for step in sent] == [1, 2, 3, 4, 5, 6, 8, 9]


async def test_a_standalone_turnstile_goes_straight_to_step_8(respx_mock, session, monkeypatch):
    serve_turnstile(session, TURNSTILE_PAGE_URL, "big-array-reply")
    sent = mock_api(respx_mock, {1: IDENTITY, 10: {"now_version": "b"}, **turnstile_answers("tok")})
    waits = record_waits(monkeypatch, sent)

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        await client.solve_cloudflare_turnstile_challenge(session, f"{SITE}/login", "0x4AAA")

    assert waits == []
    assert [step["step"] for step in sent] == [1, 10, 4, 5, 6, 8]


async def test_a_turnstile_run_returns_the_step_8_token(respx_mock, session):
    serve_turnstile(session, TURNSTILE_PAGE_URL, "big-array-reply")
    sent = mock_api(respx_mock, {1: IDENTITY, 10: {"now_version": "b"}, **turnstile_answers("tok")})

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        token = await client.solve_cloudflare_turnstile_challenge(
            session, f"{SITE}/login", "0x4AAA", action="login"
        )

    assert token == CloudflareTurnstileToken(token="tok", browser=BROWSER)
    assert [step["step"] for step in sent] == [1, 10, 4, 5, 6, 8]
    # A standalone widget sends both action and cdata on step 4, even empty.
    assert sent[2] == task(
        4,
        turnstile_page=b64(TURNSTILE_PAGE),
        websiteURL=f"{SITE}/login",
        first_flow_data_5s_turnPageUrl=TURNSTILE_PAGE_URL,
        action="login",
        cdata="",
    )
    # ...and none of the challenge-page state on step 8.
    assert sent[5] == task(
        8,
        small_flow="big-array-reply",
        is_click=False,
        turnstile_script_payload={"s": 4},
        big_array_payload={"s": 6},
    )
    frame, first_flow, big_array = session.requests[0], session.requests[1], session.requests[5]
    assert (frame.url, dict(frame.headers)["referer"]) == (TURNSTILE_PAGE_URL, f"{SITE}/login")
    assert (first_flow.body, dict(first_flow.headers)["cf-chl"]) == (b"enc-4", "ts-ch")
    assert "cookie" in dict(first_flow.headers)
    assert (big_array.body, "cookie" in dict(big_array.headers)) == (b"enc-6", False)
    assert not session.closed


@pytest.mark.parametrize(("length", "clicks"), [(11_999, False), (12_000, True)])
async def test_a_long_big_array_reply_asks_for_a_click(respx_mock, session, length, clicks):
    serve_turnstile(session, TURNSTILE_PAGE_URL, "x" * length)
    sent = mock_api(respx_mock, {1: IDENTITY, 10: {"now_version": "b"}, **turnstile_answers("tok")})

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        await client.solve_cloudflare_turnstile_challenge(session, TARGET_URL, "0x4AAA")

    steps = [step["step"] for step in sent]
    # Step 8 is told whether step 7 ran.
    assert sent[-1]["is_click"] is clicks
    if not clicks:
        assert steps == [1, 10, 4, 5, 6, 8]
        assert sent[-1]["small_flow"] == "x" * length
        return
    assert steps == [1, 10, 4, 5, 6, 7, 8]
    assert sent[5] == task(
        7,
        big_array_response="x" * length,
        big_array_payload={"s": 6},
        first_flow_data_5s_turnPageUrl=TURNSTILE_PAGE_URL,
        turnstile_script=SCRIPT_ANSWER,
    )
    # The reply to the click payload stands in for the big-array one.
    assert sent[6]["small_flow"] == "click-reply"
    click = session.requests[-1]
    assert (click.method, click.body, "cookie" in dict(click.headers)) == ("POST", b"enc-7", True)


async def test_failed_probes_are_retried_or_done_without(respx_mock, session):
    serve_turnstile(session, TURNSTILE_PAGE_URL, "big-array-reply")
    # The status and image probes get one retry; the token probe goes without.
    session.serve("GET", STATUS_URL, [lkrequest.LkTimeoutError("timed out"), FakeResponse()])
    image = FakeResponse(PNG, headers={"content-type": "image/png"})
    session.serve("GET", PNG_URL, [lkrequest.LkTimeoutError("timed out"), image])
    session.serve("GET", TOKEN_URL, lkrequest.LkTimeoutError("timed out"))
    sent = mock_api(respx_mock, {1: IDENTITY, 10: {"now_version": "b"}, **turnstile_answers("tok")})

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        token = await client.solve_cloudflare_turnstile_challenge(session, TARGET_URL, "0x4AAA")

    assert token.token == "tok"
    big_array = sent[4]
    assert (big_array["status"], big_array["png_base64"], big_array["ok_token"]) == (
        "status_200",
        b64(PNG),
        "",
    )
    probes = [request.url for request in session.requests if request.method == "GET"]
    assert probes.count(STATUS_URL) == 2
    assert probes.count(PNG_URL) == 2


@pytest.mark.parametrize(
    ("image", "reason"),
    [
        (FakeResponse(PNG, headers={"content-type": "image/jpeg"}), "not a PNG"),
        (FakeResponse(b"", headers={"content-type": "image/png"}), "empty"),
    ],
)
async def test_a_probe_image_that_is_not_a_png_fails_the_run(respx_mock, session, image, reason):
    serve_turnstile(session, TURNSTILE_PAGE_URL, "big-array-reply")
    session.serve("GET", PNG_URL, image)
    mock_api(respx_mock, {1: IDENTITY, 10: {"now_version": "b"}, **turnstile_answers("tok")})

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        with pytest.raises(CloudflareError, match=reason):
            await client.solve_cloudflare_turnstile_challenge(session, TARGET_URL, "0x4AAA")
    assert not session.closed


async def test_a_step_answer_missing_a_field_names_it(respx_mock, session):
    session.serve("GET", TURNSTILE_PAGE_URL, FakeResponse(TURNSTILE_PAGE))
    incomplete = {key: value for key, value in SCRIPT_ANSWER.items() if key != "TurnstilecH"}
    mock_api(respx_mock, {1: IDENTITY, 10: {"now_version": "b"}, 4: incomplete})

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        with pytest.raises(CloudflareError, match="step 4 returned no TurnstilecH"):
            await client.solve_cloudflare_turnstile_challenge(session, TARGET_URL, "0x4AAA")


async def test_a_failed_browser_request_carries_its_cause(respx_mock, session):
    failure = lkrequest.ProxyError("proxy refused")
    session.serve("GET", f"{SITE}/cdn-cgi/challenge-platform/scripts/jsd/main.js?ray=ray1", failure)
    mock_api(respx_mock, {1: IDENTITY})

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        with pytest.raises(CloudflareBrowserRequestError, match="proxy refused") as excinfo:
            await client.solve_cloudflare_challenge(session, TARGET_URL, JSD_PAGE)

    assert excinfo.value.__cause__ is failure
    assert not session.closed


UA_158 = UA_157.replace("Chrome/157", "Chrome/158")
#: Step 1's answer once the service has retired Chrome 157.
IDENTITY_158 = {**IDENTITY, "user_agent": UA_158, "sec_ch_ua_full_version": '"158.0.0.0"'}
JSD_PAGE = "<html><script>window.__CF$cv$params={r:'ray1'};</script></html>"
JSD_ANSWER = {"finally_url": f"{SITE}/finally", "encodePayload": "jsd-submission"}


def serve_jsd(session: FakeSession) -> None:
    """Every Cloudflare endpoint one JSD run touches, after the page itself."""
    session.serve(
        "GET",
        f"{SITE}/cdn-cgi/challenge-platform/scripts/jsd/main.js?ray=ray1",
        FakeResponse(status=302, headers={"location": "/next"}),
    )
    session.serve("GET", f"{SITE}/next", FakeResponse("jsd-script"))
    session.serve("POST", f"{SITE}/finally", FakeResponse("ok"), body="jsd-submission")


async def test_the_workflows_present_the_browser_of_one_step_1(respx_mock, session):
    serve_jsd(session)
    sent = mock_api(respx_mock, {1: IDENTITY, 11: JSD_ANSWER})

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        browser = await client.cloudflare_browser()
        for _ in range(2):
            clearance = await client.solve_cloudflare_challenge(session, TARGET_URL, JSD_PAGE)
            assert clearance is not None
            assert clearance.browser == browser
        assert await client.cloudflare_browser() == browser

    assert [step["step"] for step in sent] == [1, 11, 11]
    assert not session.closed


async def test_a_retired_browser_is_dropped_and_the_error_raised(respx_mock, session):
    serve_jsd(session)
    sent = mock_api(
        respx_mock,
        {1: [IDENTITY, IDENTITY_158], 11: [Refusal("Cloudflare_UA_NOT_SUPPORTED"), JSD_ANSWER]},
    )

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        with pytest.raises(ApiError) as excinfo:
            await client.solve_cloudflare_challenge(session, TARGET_URL, JSD_PAGE)
        assert excinfo.value.error_code == "Cloudflare_UA_NOT_SUPPORTED"
        # The page and the session are the caller's, so the run is not retried...
        assert [step["step"] for step in sent] == [1, 11]
        # ...but the next browser comes from a new step 1, and a run with it passes.
        assert (await client.cloudflare_browser()).user_agent == UA_158
        clearance = await client.solve_cloudflare_challenge(session, TARGET_URL, JSD_PAGE)

    assert clearance is not None
    assert clearance.browser.user_agent == UA_158
    assert [step["step"] for step in sent] == [1, 11, 1, 11]
    assert sent[3]["sec_ch_ua_full_version"] == '"158.0.0.0"'


async def test_an_unusable_address_fails_before_any_task(respx_mock, session):
    sent = mock_api(respx_mock, {})
    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        with pytest.raises(CloudflareError, match="website_url"):
            await client.solve_cloudflare_challenge(session, "example.com/login", JSD_PAGE)
        with pytest.raises(CloudflareError, match="website_url"):
            await client.solve_cloudflare_turnstile_challenge(
                session, "ftp://example.com/", "0x4AAA"
            )
    assert sent == []


@pytest.mark.parametrize("missing", ["lkrequest", "json5"])
async def test_a_missing_extra_names_what_to_install(monkeypatch, missing):
    for module in ("ezcapsolver.ext._cloudflare.workflow", "ezcapsolver.ext._cloudflare.page"):
        monkeypatch.delitem(sys.modules, module, raising=False)
    monkeypatch.setitem(sys.modules, missing, None)
    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        with pytest.raises(EzCaptchaError, match=r"ezcapsolver-py\[cf\]"):
            await client.cloudflare_browser()
        with pytest.raises(EzCaptchaError, match=r"ezcapsolver-py\[cf\]"):
            await client.solve_cloudflare_challenge(FakeSession(), TARGET_URL, JSD_PAGE)
        with pytest.raises(EzCaptchaError, match=r"ezcapsolver-py\[cf\]"):
            await client.solve_cloudflare_turnstile_challenge(FakeSession(), TARGET_URL, "0x4AAA")


async def test_a_widget_without_action_or_cdata_sends_them_empty(respx_mock, session):
    serve_turnstile(session, TURNSTILE_PAGE_URL, "big-array-reply")
    sent = mock_api(respx_mock, {1: IDENTITY, 10: {"now_version": "b"}, **turnstile_answers("tok")})

    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        await client.solve_cloudflare_turnstile_challenge(session, TARGET_URL, "0x4AAA")

    assert (sent[2]["action"], sent[2]["cdata"]) == ("", "")
