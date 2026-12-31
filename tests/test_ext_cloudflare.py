"""The Cloudflare workflows in ezcapsolver.ext.

The workflows themselves have no unit tests: they follow the reference flow,
which changes often. ``ezcapsolver/ext/_cloudflare/README.md`` says how to
check a change. Only what the SDK adds to the reference flow is tested here:
the hint to install the ``cf`` extra, and the checks that keep a page from
aiming the caller's session off its site. Those run against a fake session and
a respx-mocked API, so nothing touches the network.
"""

from __future__ import annotations

import json
import sys
from typing import Any

import httpx
import pytest

from ezcapsolver import ApiError, AsyncEzCapSolverClient, EzCaptchaError
from ezcapsolver.ext import CloudflareError

from .conftest import CLIENT_KEY, SYNC_TASK_URL

TARGET_URL = "https://example.com/"
#: A page carrying a challenge, so the call cannot end before the workflow loads.
CHALLENGE_PAGE = "<html><script>window._cf_chl_opt={};cf_chl_rt_tk</script></html>"
#: The script address a challenge page names.
SCRIPT_PATH = "/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1?ray=8f00aa11"
#: A JSD page, the main.js address it loads first, and where main.js redirects.
JSD_PAGE = "<html><script>window.__CF$cv$params={r:'8f00aa11',t:'MTcwMA=='};</script></html>"
MAIN_JS_URL = "https://example.com/cdn-cgi/challenge-platform/scripts/jsd/main.js?ray=8f00aa11"
JSD_SCRIPT_PATH = "/cdn-cgi/challenge-platform/h/b/scripts/jsd/1a2b3c/main.js"
#: The browser step 1 names.
BROWSER = {
    "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36",
    "sec_ch_ua": '"Chromium";v="157", "Google Chrome";v="157"',
    "sec_ch_ua_full_version": "157.0.7000.100",
    "sec_ch_ua_full_version_list": '"Chromium";v="157.0.7000.100"',
    "accept_language": "en-US,en;q=0.9",
    "sec_ch_ua_platform_version": '"19.0.0"',
}
#: Addresses that leave the site once appended to it, or once a URL parser reads them.
OFF_SITE_ADDRESSES = [
    "@127.0.0.1:2379/v2/keys",
    ":1@127.0.0.1:2379/v2/keys",
    "\t@127.0.0.1:2379/v2/keys",
    ".attacker.example/x",
    "attacker.example/x",
    ":8080/x",
    "//127.0.0.1:2379/v2/keys",
    "/\\127.0.0.1:2379/v2/keys",
    "/\t/127.0.0.1:2379/v2/keys",
    "http://127.0.0.1:2379/v2/keys",
]


class FakeResponse:
    """The part of an lkrequest response the workflow reads."""

    def __init__(self, status_code: int, body: str = "", location: str = "") -> None:
        self.status_code = status_code
        self.headers = {"location": location} if location else {}
        self.body = body

    def text(self) -> str:
        """Return the body."""
        return self.body


class FakeSession:
    """Answers the URLs it is given, 404 for any other, and records every request."""

    def __init__(self, responses: dict[str, FakeResponse] | None = None) -> None:
        self.responses = responses or {}
        self.requested: list[str] = []

    async def get(self, url: str, **options: Any) -> FakeResponse:
        """Record a GET and answer it."""
        self.requested.append(url)
        return self.responses.get(url, FakeResponse(404))

    async def post(self, url: str, **options: Any) -> FakeResponse:
        """Record a POST and answer it."""
        self.requested.append(url)
        return self.responses.get(url, FakeResponse(404))

    def get_cookies(self, url: str) -> list[tuple[str, str]]:
        """Hold no cookies."""
        return []


def mock_api(respx_mock: Any) -> list[dict[str, Any]]:
    """Name the browser at step 1 and refuse every other step; return the tasks sent."""
    sent: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        task = json.loads(request.content)["task"]
        sent.append(task)
        if task["step"] == 1:
            return httpx.Response(200, json={"errorId": 0, "status": "ready", "solution": BROWSER})
        return httpx.Response(
            200, json={"errorId": 1, "errorCode": "ERROR_TEST", "errorDescription": "refused"}
        )

    respx_mock.post(SYNC_TASK_URL).mock(side_effect=respond)
    return sent


def challenge_page(script_address: str, history_path: str = "/?__cf_chl_rt_tk=tok") -> str:
    """A challenge page naming the two addresses, each as a JavaScript string literal."""
    return (
        "<html><script>window._cf_chl_opt={cvId:'3',cZone:'example.com',cType:'managed',"
        "cRay:'8f00aa11',cH:'h',cUPMDTk:'/?__cf_chl_tk=tok',cFPWv:'b',cITimeS:'1700000000',"
        "fa:'/?__cf_chl_f_tk=tok',md:'m'};"
        f"var a=document.createElement('script');a.src={json.dumps(script_address)};"
        f"history.replaceState(null,null,{json.dumps(history_path)});</script></html>"
    )


@pytest.mark.parametrize("missing", ["lkrequest", "json5", "zstandard"])
async def test_a_missing_extra_names_what_to_install(monkeypatch, missing):
    # Reload every module of the package but the models, which `import ezcapsolver` loads.
    for module in [name for name in sys.modules if name.startswith("ezcapsolver.ext._cloudflare.")]:
        if not module.endswith(".models"):
            monkeypatch.delitem(sys.modules, module)
    monkeypatch.setitem(sys.modules, missing, None)
    # Never used: the workflow fails to load before it would send anything.
    session: Any = object()
    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        with pytest.raises(EzCaptchaError, match=r"ezcapsolver-py\[cf\]"):
            await client.cloudflare_browser()
        with pytest.raises(EzCaptchaError, match=r"ezcapsolver-py\[cf\]"):
            await client.solve_cloudflare_challenge(session, TARGET_URL, CHALLENGE_PAGE)
        with pytest.raises(EzCaptchaError, match=r"ezcapsolver-py\[cf\]"):
            await client.solve_cloudflare_turnstile_challenge(session, TARGET_URL, "0x4AAA")


@pytest.mark.parametrize("address", OFF_SITE_ADDRESSES)
async def test_a_script_address_off_the_site_fails_before_any_request(respx_mock, address):
    sent = mock_api(respx_mock)
    session: Any = FakeSession()
    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        with pytest.raises(CloudflareError, match="script address is not a path on the site"):
            await client.solve_cloudflare_challenge(session, TARGET_URL, challenge_page(address))
    assert session.requested == []
    assert [task["step"] for task in sent] == [1]


async def test_a_history_path_off_the_site_fails_before_any_request(respx_mock):
    sent = mock_api(respx_mock)
    session: Any = FakeSession()
    page = challenge_page(SCRIPT_PATH, "@127.0.0.1:2379/?__cf_chl_rt_tk=tok")
    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        with pytest.raises(CloudflareError, match="history path is not a path on the site"):
            await client.solve_cloudflare_challenge(session, TARGET_URL, page)
    assert session.requested == []
    assert [task["step"] for task in sent] == [1]


async def test_a_script_address_on_the_site_is_loaded_from_the_site(respx_mock):
    sent = mock_api(respx_mock)
    script_url = f"https://example.com{SCRIPT_PATH}"
    session: Any = FakeSession({script_url: FakeResponse(200, "the script")})
    page = challenge_page(SCRIPT_PATH)
    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        # Step 2 is refused, which ends the run once the script is loaded.
        with pytest.raises(ApiError):
            await client.solve_cloudflare_challenge(session, TARGET_URL, page)
    assert session.requested == [script_url]
    assert [task["step"] for task in sent] == [1, 2]


@pytest.mark.parametrize(
    "location",
    [
        "http://127.0.0.1:2379/v2/keys",
        "//127.0.0.1:2379/v2/keys",
        "https://example.com@127.0.0.1:2379/v2/keys",
        "https://example.com.attacker.example/x",
        "https://example.com:8443/x",
    ],
)
async def test_a_jsd_redirect_off_the_site_is_not_followed(respx_mock, location):
    sent = mock_api(respx_mock)
    session: Any = FakeSession({MAIN_JS_URL: FakeResponse(302, location=location)})
    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        with pytest.raises(CloudflareError, match="redirects off the site's origin"):
            await client.solve_cloudflare_challenge(session, TARGET_URL, JSD_PAGE)
    assert session.requested == [MAIN_JS_URL]
    assert [task["step"] for task in sent] == [1]


@pytest.mark.parametrize("location", [JSD_SCRIPT_PATH, f"https://example.com{JSD_SCRIPT_PATH}"])
async def test_a_jsd_redirect_on_the_site_is_followed(respx_mock, location):
    sent = mock_api(respx_mock)
    script_url = f"https://example.com{JSD_SCRIPT_PATH}"
    session: Any = FakeSession(
        {
            MAIN_JS_URL: FakeResponse(302, location=location),
            script_url: FakeResponse(200, "the script"),
        }
    )
    async with AsyncEzCapSolverClient(CLIENT_KEY) as client:
        # Step 11 is refused, which ends the run once the script is loaded.
        with pytest.raises(ApiError):
            await client.solve_cloudflare_challenge(session, TARGET_URL, JSD_PAGE)
    assert session.requested == [MAIN_JS_URL, script_url]
    assert [task["step"] for task in sent] == [1, 11]
