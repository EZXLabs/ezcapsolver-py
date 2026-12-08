"""Get a token for a standalone Cloudflare Turnstile widget in one call.

Task type: ``CloudFlareTaskProxyless`` (every step run inside the call)

Needs the ``cf`` extra: ``pip install 'ezcapsolver-py[cf]'``.

The service never visits the site: the call asks it which browser to present,
then loads and works through the widget on Cloudflare itself, through
``EZCAPTCHA_PROXY`` when it is set, with that browser's headers and TLS
fingerprint. Submit the token with the same browser's headers.

Docs: https://docs.ezxlabs.com/docs/captcha/api
"""

import asyncio
import os

from ezcapsolver import AsyncEzCapSolverClient
from ezcapsolver.ext import CloudflareTurnstile


async def main() -> None:
    async with AsyncEzCapSolverClient("YOUR_API_KEY") as client:
        token = await client.solve_cloudflare_turnstile_workflow(
            CloudflareTurnstile(
                website_url="https://example.com/login",
                website_key="0x4AAAAAAA...",
                # Leave action and cdata out when the widget sets none; they go
                # out as empty strings.
                action="login",
                proxy=os.environ.get("EZCAPTCHA_PROXY"),
            )
        )
        print(f"Token:      {token.token[:64]}...")
        print(f"User-Agent: {token.browser.user_agent}")
        print(f"Balance:    {await client.get_balance()}")


if __name__ == "__main__":
    asyncio.run(main())
