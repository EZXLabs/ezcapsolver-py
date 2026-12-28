"""The browser and the results of the Cloudflare workflows."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True, kw_only=True)
class CloudflareBrowser:
    """A browser identity the service supports, as step 1 returns it.

    The workflows send these headers on every request through your session,
    whose TLS fingerprint should be that of the same Chrome version. Send them
    when you fetch the page too.

    Attributes:
        user_agent: ``User-Agent`` header.
        sec_ch_ua: ``Sec-CH-UA`` header.
        sec_ch_ua_full_version: ``Sec-CH-UA-Full-Version`` header.
        sec_ch_ua_full_version_list: ``Sec-CH-UA-Full-Version-List`` header.
        accept_language: ``Accept-Language`` header.
        sec_ch_ua_platform_version: ``Sec-CH-UA-Platform-Version`` header.
    """

    user_agent: str
    sec_ch_ua: str
    sec_ch_ua_full_version: str
    sec_ch_ua_full_version_list: str
    accept_language: str
    sec_ch_ua_platform_version: str


@dataclass(frozen=True, slots=True, kw_only=True)
class CloudflareClearance:
    """What clearing a Cloudflare challenge leaves behind.

    Attributes:
        cookies: Cookies the session holds for the page, ``cf_clearance`` among
            them; the session keeps them too. When a name appears more than
            once, the first one is kept.
        body: Body of the response to the final submission of a challenge
            page; when that submission answered with a redirect, the response
            headers as a JSON object instead, ``location`` among them. Empty
            for a JSD challenge.
        browser: The browser the run presented itself as. The cookies are tied
            to it: send these headers, with a matching TLS fingerprint and from
            the same IP, on every request that carries them.
    """

    cookies: dict[str, str]
    body: str
    browser: CloudflareBrowser


@dataclass(frozen=True, slots=True, kw_only=True)
class CloudflareTurnstileToken:
    """A Turnstile token, and the browser it was produced for.

    Attributes:
        token: Token to submit with the protected form.
        browser: The browser the run presented itself as; submit the token with
            these headers.
    """

    token: str
    browser: CloudflareBrowser
