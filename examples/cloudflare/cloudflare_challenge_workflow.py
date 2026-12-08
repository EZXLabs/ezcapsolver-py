"""Clear a Cloudflare challenge in one call and get the cookies it leaves.

Task type: ``CloudFlareTaskProxyless`` (every step run inside the call)

Needs the ``cf`` extra: ``pip install 'ezcapsolver-py[cf]'``.

The call tells a 5-second challenge from a JSD one itself. The service never
visits the site: the call asks it which browser to present, then sends every
request to the site and to Cloudflare itself, through ``EZCAPTCHA_PROXY`` when
it is set, with that browser's headers and TLS fingerprint. Keep using the same
browser and IP for the requests that carry the cookies.

Docs: https://docs.ezxlabs.com/docs/captcha/api
"""

import asyncio
import os

from ezcapsolver import AsyncEzCapSolverClient
from ezcapsolver.ext import CloudflareChallenge


async def main() -> None:
    async with AsyncEzCapSolverClient("YOUR_API_KEY") as client:
        clearance = await client.solve_cloudflare_challenge_workflow(
            CloudflareChallenge(
                target_url="https://example.com/",
                proxy=os.environ.get("EZCAPTCHA_PROXY"),
            )
        )
        if clearance is None:
            print("Challenge:  none on this page")
        else:
            for name, value in clearance.cookies.items():
                print(f"Cookie:     {name}={value}")
            print(f"User-Agent: {clearance.browser.user_agent}")
            print(f"Body:       {len(clearance.body)} characters")
        print(f"Balance:    {await client.get_balance()}")


if __name__ == "__main__":
    asyncio.run(main())
