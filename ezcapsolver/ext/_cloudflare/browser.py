"""The browser a Cloudflare run presents itself as.

Cloudflare compares what each request claims against how it is sent, so every
header set here is the reference flow's dict for that request, in its order, and
the run sends each one in exactly that order. The TLS fingerprint follows the
Chrome version step 1 names.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from .address import CHALLENGES_ORIGIN
from .models import CloudflareBrowser

#: Request headers, in the order they are sent.
type Headers = list[tuple[str, str]]

#: ``Accept-Encoding`` Chrome sends.
ACCEPT_ENCODING = "gzip, deflate, br, zstd"
#: ``Accept`` of a document navigation and of the final 5-second submission.
DOCUMENT_ACCEPT = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,"
    "image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
)
#: ``Accept`` of loading a Turnstile frame.
FRAME_ACCEPT = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,image/jxl,image/avif,"
    "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
)
#: ``Accept`` of the probe image.
IMAGE_ACCEPT = "image/jxl,image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8"
#: Content type of every challenge payload post.
FLOW_CONTENT_TYPE = "text/plain;charset=UTF-8"
#: Content type of the final 5-second submission.
FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"
#: ``Sec-CH-UA-Platform``, fixed by the reference flow.
PLATFORM = '"Windows"'
#: ``Sec-CH-UA-Bitness``, fixed by the reference flow.
BITNESS = '"64"'
#: ``Sec-CH-UA-Arch``, fixed by the reference flow.
ARCH = '"x86"'
#: ``Sec-CH-UA-Model``, fixed by the reference flow.
MODEL = '""'
#: ``Sec-CH-UA-Mobile``, fixed by the reference flow.
MOBILE = "?0"
#: What replaces proxy credentials in an error message.
REDACTED = "[REDACTED]"

_CHROME_VERSION = re.compile(r"Chrome/(\d+)")


def chrome_major(user_agent: str) -> int | None:
    """Return the Chrome major version a user agent names, or ``None``."""
    found = _CHROME_VERSION.search(user_agent)
    return int(found[1]) if found else None


def scrub(message: str, proxy: str | None) -> str:
    """Replace every form the proxy credentials could take in a message.

    That is the whole proxy address, and its password and user-password pair,
    each both as written and percent-decoded.
    """
    if not proxy:
        return message
    secrets = {proxy}
    try:
        parts = urlsplit(proxy)
        username, password = parts.username, parts.password
    except ValueError:
        username = password = None
    if password:
        for secret in (f"{username or ''}:{password}", password):
            secrets.update((secret, unquote(secret)))
    # Longest first, so a whole address is replaced before a piece of it.
    for secret in sorted(secrets, key=len, reverse=True):
        if secret:
            message = message.replace(secret, REDACTED)
    return message


@dataclass(frozen=True, slots=True)
class HeaderSets:
    """The header set of every browser-side request.

    Each one is the reference flow's dict for the function its docstring names.

    Attributes:
        identity: The browser every request presents.
    """

    identity: CloudflareBrowser

    def navigation(self) -> Headers:
        """Return the headers of the first visit to the target page.

        The reference flow leaves this request to its caller, so these are what
        Chrome sends for a top-level navigation.
        """
        browser = self.identity
        return [
            ("sec-ch-ua", browser.sec_ch_ua),
            ("sec-ch-ua-mobile", MOBILE),
            ("sec-ch-ua-platform", PLATFORM),
            ("upgrade-insecure-requests", "1"),
            ("user-agent", browser.user_agent),
            ("accept", DOCUMENT_ACCEPT),
            ("sec-fetch-site", "none"),
            ("sec-fetch-mode", "navigate"),
            ("sec-fetch-user", "?1"),
            ("sec-fetch-dest", "document"),
            ("accept-encoding", ACCEPT_ENCODING),
            ("accept-language", browser.accept_language),
            ("priority", "u=0, i"),
        ]

    def challenge_script(self, referer: str) -> Headers:
        """Return the headers of loading the 5-second challenge script (``get_5s_script``)."""
        browser = self.identity
        return [
            ("sec-ch-ua-full-version-list", browser.sec_ch_ua_full_version_list),
            ("sec-ch-ua-platform", PLATFORM),
            ("sec-ch-ua", browser.sec_ch_ua),
            ("sec-ch-ua-bitness", BITNESS),
            ("sec-ch-ua-model", MODEL),
            ("sec-ch-ua-mobile", MOBILE),
            ("sec-ch-ua-arch", ARCH),
            ("sec-ch-ua-full-version", browser.sec_ch_ua_full_version),
            ("user-agent", browser.user_agent),
            ("sec-ch-ua-platform-version", browser.sec_ch_ua_platform_version),
            ("accept", "*/*"),
            ("sec-fetch-site", "same-origin"),
            ("sec-fetch-mode", "no-cors"),
            ("sec-fetch-dest", "script"),
            ("referer", referer),
            ("accept-encoding", ACCEPT_ENCODING),
            ("accept-language", browser.accept_language),
        ]

    def challenge_flow(self, body: str, c_h: str, origin: str, referer: str) -> Headers:
        """Return the headers of posting a payload to the 5-second ``first_flow_url``.

        Used by ``get_5s_first_flow`` and ``post_small_array_payload``.
        """
        browser = self.identity
        return [
            ("content-length", _length(body)),
            ("sec-ch-ua-full-version-list", browser.sec_ch_ua_full_version_list),
            ("sec-ch-ua-platform", PLATFORM),
            ("sec-ch-ua", browser.sec_ch_ua),
            ("sec-ch-ua-bitness", BITNESS),
            ("cf-chl-ra", "0"),
            ("sec-ch-ua-mobile", MOBILE),
            ("sec-ch-ua-model", MODEL),
            ("sec-ch-ua-arch", ARCH),
            ("sec-ch-ua-full-version", browser.sec_ch_ua_full_version),
            ("user-agent", browser.user_agent),
            ("content-type", FLOW_CONTENT_TYPE),
            ("cf-chl", c_h),
            ("sec-ch-ua-platform-version", browser.sec_ch_ua_platform_version),
            ("accept", "*/*"),
            ("origin", origin),
            ("sec-fetch-site", "same-origin"),
            ("sec-fetch-mode", "cors"),
            ("sec-fetch-dest", "empty"),
            ("referer", referer),
            ("accept-encoding", ACCEPT_ENCODING),
            ("accept-language", browser.accept_language),
            # Where the jar's cookies go: lkrequest merges them into this
            # explicit, empty Cookie header.
            ("cookie", ""),
            ("priority", "u=1, i"),
        ]

    def turnstile_page(self, referer: str) -> Headers:
        """Return the headers of loading a Turnstile frame (``get_turnstile_page``)."""
        browser = self.identity
        return [
            ("sec-ch-ua", browser.sec_ch_ua),
            ("sec-ch-ua-mobile", MOBILE),
            ("sec-ch-ua-platform", PLATFORM),
            ("upgrade-insecure-requests", "1"),
            ("user-agent", browser.user_agent),
            ("accept", FRAME_ACCEPT),
            ("sec-fetch-site", "cross-site"),
            ("sec-fetch-mode", "navigate"),
            ("sec-fetch-user", "?1"),
            ("sec-fetch-dest", "iframe"),
            ("sec-fetch-storage-access", "active"),
            ("referer", referer),
            ("accept-encoding", ACCEPT_ENCODING),
            ("accept-language", browser.accept_language),
            ("priority", "u=0, i"),
        ]

    def turnstile_flow(
        self, body: str, turnstile_ch: str, referer: str, *, cookie_slot: bool
    ) -> Headers:
        """Return the headers of posting a payload to the Turnstile ``second_flow_url``.

        ``cookie_slot`` adds the empty Cookie header the reference flow sends on
        the first flow and the click posts (``get_turnstile_first_flow``,
        ``post_click_array_payload``) but not on the big-array one
        (``post_big_array_payload``).
        """
        browser = self.identity
        cookie = [("cookie", "")] if cookie_slot else []
        return [
            ("content-length", _length(body)),
            ("sec-ch-ua-platform", PLATFORM),
            ("user-agent", browser.user_agent),
            ("sec-ch-ua", browser.sec_ch_ua),
            ("content-type", FLOW_CONTENT_TYPE),
            ("cf-chl", turnstile_ch),
            ("cf-chl-ra", "0"),
            ("sec-ch-ua-mobile", MOBILE),
            ("accept", "*/*"),
            ("origin", CHALLENGES_ORIGIN),
            ("sec-fetch-site", "same-origin"),
            ("sec-fetch-mode", "cors"),
            ("sec-fetch-dest", "empty"),
            ("sec-fetch-storage-access", "active"),
            ("referer", referer),
            ("accept-encoding", ACCEPT_ENCODING),
            ("accept-language", browser.accept_language),
            *cookie,
            ("priority", "u=1, i"),
        ]

    def status_probe(self) -> Headers:
        """Return the headers of probing ``status_url`` (``get_status``)."""
        browser = self.identity
        return [
            ("cache-control", "max-age=0"),
            ("user-agent", browser.user_agent),
            ("accept", "*/*"),
            ("sec-fetch-site", "same-origin"),
            ("sec-fetch-mode", "cors"),
            ("sec-fetch-dest", "empty"),
            ("accept-encoding", ACCEPT_ENCODING),
            ("accept-language", browser.accept_language),
            ("priority", "u=1, i"),
        ]

    def image_probe(self, referer: str) -> Headers:
        """Return the headers of fetching the probe image at ``png_url`` (``get_png``)."""
        browser = self.identity
        return [
            ("sec-ch-ua-platform", PLATFORM),
            ("user-agent", browser.user_agent),
            ("sec-ch-ua", browser.sec_ch_ua),
            ("sec-ch-ua-mobile", MOBILE),
            ("accept", IMAGE_ACCEPT),
            ("sec-fetch-site", "same-origin"),
            ("sec-fetch-mode", "no-cors"),
            ("sec-fetch-dest", "image"),
            ("sec-fetch-storage-access", "active"),
            ("referer", referer),
            ("accept-encoding", ACCEPT_ENCODING),
            ("accept-language", browser.accept_language),
            ("priority", "i"),
        ]

    def token_probe(self) -> Headers:
        """Return the headers of probing ``token_url`` for ``cf-chl-peek`` (``get_ok_token``)."""
        browser = self.identity
        return [
            ("pragma", "no-cache"),
            ("cache-control", "no-cache"),
            ("sec-ch-ua-platform", PLATFORM),
            ("user-agent", browser.user_agent),
            ("sec-ch-ua", browser.sec_ch_ua),
            ("sec-ch-ua-mobile", MOBILE),
            ("accept", "*/*"),
            ("origin", CHALLENGES_ORIGIN),
            ("sec-fetch-site", "same-site"),
            ("sec-fetch-mode", "cors"),
            ("sec-fetch-dest", "empty"),
            ("accept-encoding", ACCEPT_ENCODING),
            ("accept-language", browser.accept_language),
            ("priority", "u=1, i"),
        ]

    def challenge_submit(self, body: str, origin: str, referer: str) -> Headers:
        """Return the headers of the final 5-second submission (``send_hash``).

        It is a form posted back to the page, as a document navigation.
        """
        browser = self.identity
        return [
            ("content-length", _length(body)),
            ("cache-control", "max-age=0"),
            ("sec-ch-ua", browser.sec_ch_ua),
            ("sec-ch-ua-mobile", MOBILE),
            ("sec-ch-ua-full-version", browser.sec_ch_ua_full_version),
            ("sec-ch-ua-arch", ARCH),
            ("sec-ch-ua-platform", PLATFORM),
            ("sec-ch-ua-platform-version", browser.sec_ch_ua_platform_version),
            ("sec-ch-ua-model", MODEL),
            ("sec-ch-ua-bitness", BITNESS),
            ("sec-ch-ua-full-version-list", browser.sec_ch_ua_full_version_list),
            ("origin", origin),
            ("content-type", FORM_CONTENT_TYPE),
            ("upgrade-insecure-requests", "1"),
            ("user-agent", browser.user_agent),
            ("accept", DOCUMENT_ACCEPT),
            ("sec-fetch-site", "same-origin"),
            ("sec-fetch-mode", "navigate"),
            ("sec-fetch-user", "?1"),
            ("sec-fetch-dest", "document"),
            ("referer", referer),
            ("accept-encoding", ACCEPT_ENCODING),
            ("accept-language", browser.accept_language),
            ("cookie", ""),
            ("priority", "u=0, i"),
        ]

    def jsd_script(self) -> Headers:
        """Return the headers of loading the JSD or precursor script (``scrawl_jsd_page``)."""
        browser = self.identity
        return [
            ("sec-ch-ua-platform", PLATFORM),
            ("user-agent", browser.user_agent),
            ("sec-ch-ua", browser.sec_ch_ua),
            ("sec-ch-ua-mobile", MOBILE),
            ("accept", "*/*"),
            ("sec-fetch-site", "same-origin"),
            ("sec-fetch-mode", "no-cors"),
            ("sec-fetch-dest", "script"),
            ("accept-encoding", ACCEPT_ENCODING),
            ("accept-language", browser.accept_language),
        ]

    def jsd_submit(self, origin: str) -> Headers:
        """Return the headers of posting the JSD submission to ``finally_url`` (``solve_jsd``)."""
        browser = self.identity
        return [
            ("sec-ch-ua-platform", PLATFORM),
            ("user-agent", browser.user_agent),
            ("sec-ch-ua", browser.sec_ch_ua),
            ("content-type", FLOW_CONTENT_TYPE),
            ("sec-ch-ua-mobile", MOBILE),
            ("accept", "*/*"),
            ("origin", origin),
            ("sec-fetch-site", "same-origin"),
            ("sec-fetch-mode", "cors"),
            ("sec-fetch-dest", "empty"),
            ("accept-encoding", ACCEPT_ENCODING),
            ("accept-language", browser.accept_language),
            ("priority", "u=1, i"),
        ]


def _length(body: str) -> str:
    """Return the ``Content-Length`` of a text body, its UTF-8 byte count."""
    return str(len(body.encode("utf-8")))
