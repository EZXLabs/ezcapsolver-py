# Cloudflare workflows

Notes for maintainers. Users read the docstrings of the client methods in
`ezcapsolver/ext/_async_workflows.py`, which are the public documentation.

The `cf` extra adds three methods to `AsyncEzCapSolverClient`. Each one imports
`workflow.py` on first use and calls the entry point of the same name there:

| Client method                            | Does                                                |
| ---------------------------------------- | --------------------------------------------------- |
| `cloudflare_browser()`                   | Returns the browser to present; runs step 1 once    |
| `solve_cloudflare_challenge()`           | Clears a challenge page, or a JSD or precursor page |
| `solve_cloudflare_turnstile_challenge()` | Gets the token of a standalone Turnstile widget     |

## Layout

The flows follow the reference flow, `CloudFlare.py` (v0.2), which is one
class in one file. `workflow.py` is the same flow as functions, under the same
names and in the same order, so the two can be read side by side:

- The patterns and `_replace_precursor_btoa` at the top are the reference
  flow's, and so are the dataclasses after them, but for four. Three of those
  are models in `tasks.py`, because steps take them back, and
  `EncodedPayloadResponse` is the `str` it wraps; a comment stands where each
  one would be.
- Where the reference flow sets up its instance, `workflow.py` has what the SDK
  adds: `SyncSolver` (the client), `CloudflareVersions` (what steps 1 and 10
  named), `BrowserSession` (the caller's session, and the header fields every
  request sends), then the entry point `cloudflare_browser` and the helpers
  that keep and renew the answers of steps 1 and 10.
- Then come the reference methods, from `get_support_ua_version` to
  `solve_turnstile_challenge`, with `required()`, `page_error()` and
  `is_site_path()` after `post_to_ez`. The entry point
  `solve_cloudflare_turnstile_challenge` is `solve_turnstile`, and
  `gen_turnstile_random_value` is `GenTurnstileRandomValue`.

`models.py` holds the public results: `CloudflareBrowser`,
`CloudflareClearance` and `CloudflareTurnstileToken`. It stays apart because
`import ezcapsolver` loads it, which must work without the `cf` extra that
`workflow.py` imports.

## Flows

Every step is a `CloudFlareTaskProxyless` task on the synchronous endpoint.
Between steps, the caller's session fetches or posts what the last step named.

- **Challenge page** (`solve_normal_challenge`), in rounds: read
  `window._cf_chl_opt` (`scrape_5s_first_page`), then step 2 (challenge
  script) and step 3 (first flow). When step 3 names a Turnstile page, steps 4
  to 8 work through it; when it names none, step 8 runs on its own. Then step 9
  (final form) and the form posted back to the page (`send_hash`). When that
  post answers with a precursor challenge, a second round runs on it; a second
  precursor challenge ends the run.
- **JSD or precursor page** (`solve_jsd`): read `window.__CF$cv$params`,
  follow the `main.js` redirect to the script (`scrawl_jsd_page`), step 11,
  and post the submission.
- **Standalone Turnstile** (`solve_turnstile_challenge`): the kept Turnstile
  version builds the widget's page address, then steps 4 to 8.

The docstrings of those three functions list their steps in order.

The payloads of steps 2, 4, 6, 7 and 8 are base64 on the wire; they are posted
as the bytes they stand for, as `application/octet-stream`. Step 9's form and
step 11's submission go as text.

Step 7 runs only when the reply to the big-array payload is at least 12000
characters long, which asks for a click. The waits are literals, where the
reference flow has them:

- A challenge page counts them from the start of the round. With a click, it
  waits 900 to 1000 ms before step 7, and after the click post tops the round
  up to 4000 ms before step 8. Without one, it tops the round up to 3000 ms,
  then waits 30 to 50 ms more.
- A standalone Turnstile waits 1 s before step 7, and nothing else.

## Steps 1 and 10

Their answers hold until the service retires them, so `CloudflareVersions`
keeps them on the client: each runs once per client, and concurrent runs wait
for one answer instead of paying for their own. When a step answers:

- `Cloudflare_UA_NOT_SUPPORTED` at step 2 or 11: step 1 runs again at once and
  its browser is kept, then the error is raised. The caller opened the session
  for the old browser, so only the caller can start over: open a session for
  `cloudflare_browser()`, fetch the page again and call again.
- `Cloudflare_TURNSTILE_VERSION_NOT_SUPPORTED` at step 4 of a standalone
  Turnstile: step 10 runs again at once, then the error is raised; the next run
  loads the widget at the new version.

Any other refusal, from any step, is raised as it is.

## Differences from the reference flow

These are kept on purpose. Any other difference from the reference flow is a
bug.

- Steps 1 and 10 run on first use and are kept per client; the reference flow
  runs both when it is built. When a renewal fails, nothing is kept and the
  next run asks again; the reference flow keeps the old answer.
- Failures are raised, and a page without a challenge returns `None`; the
  reference flow returns `{"errorId": 1, ...}` for both.
- Only the fields a flow reads are checked, with `required()`, and a null
  field counts as missing. The reference flow passes a null on to the next
  step, also needs `socket` from step 5, and fails when step 11 returns more
  fields than it reads.
- Retired answers are recognised by their error code; the reference flow
  matches the error description.
- Steps run through the client's `sync_solve`. A step may take the client's
  `sync_timeout` (240 s by default) instead of 30 s, the API's TLS certificate
  is checked, and any `errorId` other than 0, or an answer that is not ready,
  fails the step. The reference flow posts with `verify=False` and only treats
  `errorId` 1 as a failure.
- `get_iframe_token` is not ported: the reference flow never calls it.
- Requests stay on the page's site. The script address and the history path a
  challenge page names must be paths on the site (`is_site_path()`), and the
  `main.js` redirect of a JSD page is followed only when it leads to the
  page's own `scheme://netloc`; anything else fails the run before the request
  is sent. The reference flow appends the script address to the site as text
  and follows the redirect anywhere, so a hostile page can aim the caller's
  session at another host, an internal one included, and the reply goes on to
  step 2 or 11. Keep these checks when you follow a new reference version.
- Error messages are the SDK's own. Task fields go out in `CloudflareTask`
  order, which JSON ignores.

## Making changes

| Change                                | Where                                                                    |
| ------------------------------------- | ------------------------------------------------------------------------ |
| A new reference version               | Compare it with `workflow.py` section by section, in the order they share |
| A step sends or returns another field | `CloudflareTask` in `tasks.py` or `CloudflareSolution` in `solutions.py`, then the function that runs the step |
| A header set changes                  | The `headers` dict of that request's function, in the reference flow's order |
| A wait or the click threshold changes | The literal in `solve_normal_challenge` or `solve_turnstile_challenge`, then `CloudflareStep` in `tasks.py` and both top-level READMEs |
| Another error code needs handling     | The step that answers it, as `Cloudflare_UA_NOT_SUPPORTED` is at step 2  |
| A page changes shape                  | `scrape_5s_first_page` or `scrawl_jsd_page`                              |

Keep to these rules:

- Keep code where the reference flow keeps it: name a function after the
  reference method it follows, keep the reference flow's order, and write
  inline what the reference flow writes inline, such as a retry loop or a
  base64 decode.
- A flow runs each step with `post_to_ez()` and checks the fields the next step
  needs with `required()`. Keep the order of those checks: the first missing
  field names the error. The log line `cloudflare step 5 failed` names the
  step.
- Leave a field a step does not take as `None`: `CloudflareTask` leaves `None`
  out of the request.
- Send every browser-side request through `BrowserSession`, which sends the
  headers in exactly their order.
- Behavior a caller sees goes into the client method docstrings too.
- The Rust, Go and JavaScript SDKs implement the same flows; a behavior change
  here usually needs the same change there.

## Checking a change

The workflows have no unit tests: they follow the reference flow, which changes
often, and tests of its headers, steps and waits would fail with every new
version. `tests/test_ext_cloudflare.py` only checks what the SDK adds: that a
client without the `cf` extra is told to install it, and that requests stay on
the page's site.

CI still runs ruff and mypy (strict) on this directory, so a change must pass
them:

```bash
uv run ruff format . && uv run ruff check . && uv run mypy ezcapsolver examples
```

Then run `examples/cloudflare/cloudflare_challenge.py` and
`examples/cloudflare/cloudflare_turnstile_challenge.py` against real pages
with your API key.
