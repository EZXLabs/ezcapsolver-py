"""Get a Cloudflare Turnstile token step by step, without a proxy.

Task type: ``CloudFlareTaskProxyless``

The service never visits the site here. Every step runs through the synchronous
endpoint and answers with what to request next; your own client sends those
requests, with the headers from step 1 and a TLS fingerprint that matches that
browser. This file walks the standalone Turnstile flow, the shortest of the
three:

1. Steps 1 and 10 return the browser to impersonate and the Turnstile path
   version. Run them again when a later step reports either unsupported.
2. Load the Turnstile page, built from that version and the site key, and send
   it to step 4. Post the bytes its ``encode_payload`` stands for (it is
   base64) to ``second_flow_url`` as ``application/octet-stream``, with
   ``turnstile_ch`` as the ``cf-chl`` header.
3. Step 5 reads the reply and names three probes. Fetch them, then step 6
   builds the big-array payload; post it the same way.
4. A reply of 12 000 characters or more needs step 7's click payload, whose
   reply then stands in for it.
5. Step 8 turns the last reply into the token, told whether step 7 ran.

A challenge page runs steps 2 to 9 around the same core, and a JSD or
precursor page takes step 11 alone; ``CloudflareTask`` describes both.

Docs: https://docs.ezxlabs.com/docs/captcha/api
"""

import asyncio
import random

from ezcapsolver import (
    AsyncEzCapSolverClient,
    CloudflareStep,
    CloudflareTask,
    CloudflareTurnstileScript,
)

# The page the widget sits on, with / as its path.
WEBSITE_URL = "https://example.com/"
# The widget's site key.
WEBSITE_KEY = "0x4AAAAAAA..."
# The widget's action and cdata; an empty string for one it does not set.
ACTION = "login"
CDATA = ""
# Reply length, in characters, from which step 7 is needed.
CLICK_THRESHOLD = 12_000

# What your own client captures between the steps.
# The Turnstile page, base64-encoded.
TURNSTILE_PAGE_B64 = "base64_encoded_turnstile_page"
# The reply to posting step 4's payload.
FIRST_FLOW_REPLY = "reply_to_the_step_4_payload"
# The image at png_url, base64-encoded.
PNG_B64 = "base64_encoded_png"
# The desc of the image's Server-Timing header; an empty string when it has none.
SERVER_TIMING_DESC = ""
# The cf-chl-peek header of token_url; an empty string when it is absent.
OK_TOKEN = ""
# The cf-chl-request-receipt header of status_url; an empty string when it is absent.
PROBE_STATUS = ""
# The reply to posting step 6's payload.
BIG_ARRAY_REPLY = "reply_to_the_step_6_payload"
# The reply to posting step 7's payload.
CLICK_REPLY = "reply_to_the_step_7_payload"


async def main() -> None:
    async with AsyncEzCapSolverClient("YOUR_API_KEY") as client:
        # Steps 1 and 10: the browser to impersonate, and the Turnstile version.
        browser = (await client.sync_solve(CloudflareTask(step=CloudflareStep.UA_VERSION))).solution
        print(f"User-Agent: {browser.user_agent or '-'}")
        version = await client.sync_solve(CloudflareTask(step=CloudflareStep.TURNSTILE_VERSION))
        now_version = version.solution.now_version
        if now_version is None:
            raise RuntimeError("step 10 returned no Turnstile version")

        # Load this page with your own client, then hand it to step 4.
        segment = "".join(random.choices("abcdefghijklmnopqrstuvwxyz0123456789", k=5))
        page_url = (
            f"https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/{now_version}"
            f"/turnstile/f/av0/rch/{segment}/{WEBSITE_KEY}/light/fbE/new/normal?lang=auto"
        )
        answer = await client.sync_solve(
            CloudflareTask(
                step=CloudflareStep.TURNSTILE_SCRIPT,
                website_url=WEBSITE_URL,
                turnstile_page=TURNSTILE_PAGE_B64,
                first_flow_data_5s_turn_page_url=page_url,
                # Both go out, even when the widget sets neither.
                action=ACTION,
                cdata=CDATA,
            )
        )
        script = CloudflareTurnstileScript.from_solution(answer.solution)
        # Post the bytes script.encode_payload stands for (base64-decode it) to this
        # URL, with script.turnstile_ch as the cf-chl header.
        print(f"Flow URL:   {script.second_flow_url}")

        # Step 5: what to probe before the big-array payload.
        probes = (
            await client.sync_solve(
                CloudflareTask(
                    step=CloudflareStep.TURNSTILE_FIRST_FLOW,
                    website_url=WEBSITE_URL,
                    turnstile_first_flow=FIRST_FLOW_REPLY,
                    first_flow_data_5s_turn_page_url=page_url,
                    turnstile_script=script,
                )
            )
        ).solution
        # Fetch png_url, token_url and status_url for the next four values.
        print(f"Image:      {probes.png_url or '-'}")

        # Step 6: the big-array payload, posted the same way as step 4's.
        big_array = (
            await client.sync_solve(
                CloudflareTask(
                    step=CloudflareStep.BIG_ARRAY_PAYLOAD,
                    turnstile_first_flow_data_payload=probes.payload,
                    png_base64=PNG_B64,
                    server_timing_desc=SERVER_TIMING_DESC,
                    ok_token=OK_TOKEN,
                    status=PROBE_STATUS,
                    turnstile_script_payload=script.payload,
                )
            )
        ).solution

        # Step 7, only for a long reply: a click payload, whose reply stands in.
        last_reply = BIG_ARRAY_REPLY
        clicked = len(BIG_ARRAY_REPLY) >= CLICK_THRESHOLD
        if clicked:
            await asyncio.sleep(1)
            click = (
                await client.sync_solve(
                    CloudflareTask(
                        step=CloudflareStep.CLICK_PAYLOAD,
                        big_array_response=BIG_ARRAY_REPLY,
                        big_array_payload=big_array.payload,
                        first_flow_data_5s_turn_page_url=page_url,
                        turnstile_script=script,
                    )
                )
            ).solution
            # Post it the same way, and carry on with its reply.
            print(f"Click:      {len(click.encode_payload or '')} characters")
            last_reply = CLICK_REPLY

        # Step 8: the token, from the last reply and whether step 7 ran.
        final = (
            await client.sync_solve(
                CloudflareTask(
                    step=CloudflareStep.SMALL_FLOW,
                    small_flow=last_reply,
                    is_click=clicked,
                    turnstile_script_payload=script.payload,
                    big_array_payload=big_array.payload,
                )
            )
        ).solution
        print(f"Token:      {(final.encode_payload or '')[:64]}...")
        print(f"Balance:    {await client.get_balance()}")


if __name__ == "__main__":
    asyncio.run(main())
