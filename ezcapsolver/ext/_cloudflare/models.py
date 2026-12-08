"""Inputs and results of the Cloudflare workflows."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True, kw_only=True)
class CloudflareChallenge:
    """A page that may sit behind a Cloudflare challenge, and how to reach it.

    The browser identity is not chosen here: the client asks the service which
    User-Agent and Client Hints it supports, presents that browser on every run,
    and hands it back in :attr:`CloudflareClearance.browser`.

    Attributes:
        target_url: Page on the protected site. It is fetched first, and the
            workflow only goes on when it carries a 5-second or JSD challenge.
        proxy: Proxy for every browser-side request, such as
            ``http://user:pass@host:port``. ``None`` means a direct connection.
            Calls to the EzCaptchaSolver API do not use it; they follow the
            client's own ``proxy``. Left out of ``repr`` to keep credentials out
            of logs.
    """

    target_url: str
    proxy: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class CloudflareTurnstile:
    """A standalone Turnstile widget to get a token for.

    Like :class:`CloudflareChallenge`, the browser identity comes from the
    service, and is handed back in :attr:`CloudflareTurnstileToken.browser`.

    Attributes:
        website_url: Page the widget sits on.
        website_key: The widget's site key, its ``data-sitekey``.
        action: The widget's ``action``; an empty string when it sets none.
        cdata: The widget's ``cdata``; an empty string when it sets none.
        proxy: Proxy for every browser-side request, such as
            ``http://user:pass@host:port``. ``None`` means a direct connection.
            Calls to the EzCaptchaSolver API do not use it; they follow the
            client's own ``proxy``. Left out of ``repr`` to keep credentials out
            of logs.
    """

    website_url: str
    website_key: str
    action: str = ""
    cdata: str = ""
    proxy: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class CloudflareBrowser:
    """A browser identity the service supports, as step 1 returns it.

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
        cookies: Cookies the browser holds for the target page, ``cf_clearance``
            among them. When a name appears more than once, the first one is
            kept.
        body: Body of the response to the final submission of a 5-second
            challenge. Empty for a JSD challenge, and when that submission
            answered with a redirect.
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
