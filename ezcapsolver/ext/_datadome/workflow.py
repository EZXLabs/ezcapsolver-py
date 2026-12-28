"""The entry point of the DataDome challenge workflow, which the client method calls.

This module is imported on first use, so ``import ezcapsolver`` works without
the ``dd`` extra. The steps of the flow are listed on
:meth:`ezcapsolver.AsyncEzCapSolverClient.solve_data_dome_challenge`.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Protocol
from urllib.parse import urlsplit

from ...responses import Solved
from ...solutions import DataDomeSolution
from ...tasks import DataDomeStep, DataDomeTask, Task
from .._errors import DataDomeBlockedError, DataDomeError
from .headers import BrowserProfile
from .models import DataDomeChallenge, DataDomeCookie
from .page import (
    encode_text,
    external_script_url,
    inline_script,
    is_challenged,
    is_hard_blocked,
    is_slider,
    script_hash,
)
from .session import BrowserSession, open_session
from .verdict import Submission, read_verdict, submit_delay

logger = logging.getLogger("ezcapsolver")


class SyncSolver(Protocol):
    """What the workflow needs from a client: the synchronous endpoint."""

    async def sync_solve[S](self, task: Task[S]) -> Solved[S]:
        """Run a task on the synchronous endpoint."""
        ...


async def solve_data_dome_challenge(
    solver: SyncSolver, challenge: DataDomeChallenge
) -> DataDomeCookie | None:
    """Clear the DataDome challenge in front of a page; ``None`` when there is none.

    See :meth:`ezcapsolver.AsyncEzCapSolverClient.solve_data_dome_challenge`.
    """
    target_url = _checked_url(challenge.target_url, "target_url")
    profile = BrowserProfile.create(challenge.user_agent, challenge.accept_language)
    session = open_session(profile, challenge.proxy)
    try:
        browser = BrowserSession(session, profile)
        return await _run(solver, browser, target_url, challenge.user_agent)
    finally:
        session.close()


async def _run(
    solver: SyncSolver, browser: BrowserSession, target_url: str, user_agent: str
) -> DataDomeCookie | None:
    """Run the flow in an open browser session."""
    page = await browser.get(target_url, browser.profile.navigation())
    if is_hard_blocked(page):
        raise DataDomeBlockedError("the target page is a block page")
    if not is_challenged(page):
        logger.info("datadome did not intercept the target page")
        return None

    challenge_url = await _challenge_url(solver, page, target_url, user_agent)
    slider = is_slider(challenge_url)
    logger.debug("datadome challenge located, slider=%s", slider)
    frame_headers = browser.profile.challenge_frame(target_url, slider=slider)
    challenge_page = await browser.get(challenge_url, frame_headers)
    if is_hard_blocked(challenge_page):
        raise DataDomeBlockedError("the challenge page is a block page")
    loaded_at = time.monotonic()

    script = await _challenge_script(browser, challenge_page, challenge_url)
    answer = await _answer(solver, challenge_page, challenge_url, user_agent, script)
    submission = Submission.from_answer(answer)
    wait = max(submit_delay(answer, submission) - (time.monotonic() - loaded_at), 0.0)
    logger.debug("waiting %.3fs before submitting the datadome answer", wait)
    await asyncio.sleep(wait)

    verdict = await _submit(browser, submission, challenge_url)
    cookie = read_verdict(verdict, target_url)
    logger.info("datadome challenge passed, cookie=%s", cookie.name)
    return cookie


async def _challenge_url(solver: SyncSolver, page: str, target_url: str, user_agent: str) -> str:
    """Step one: ask the service where the challenge of an intercepted page lives."""
    task = DataDomeTask(
        step=DataDomeStep.ONE,
        html_b64=encode_text(page),
        referer=target_url,
        user_agent=user_agent,
    )
    answer = (await solver.sync_solve(task)).solution
    if not answer.url:
        raise DataDomeError("step one returned no challenge url")
    return _checked_url(answer.url, "the step one challenge url")


async def _answer(
    solver: SyncSolver, challenge_page: str, challenge_url: str, user_agent: str, script: str
) -> DataDomeSolution:
    """Steps two and three: ask whether the script is cached, then for the answer.

    The script itself is sent only when the service does not cache it already.
    """
    hash_ = script_hash(script)
    cached = await _script_cached(solver, hash_)
    logger.debug("probed the datadome script cache, hash=%s cached=%s", hash_, cached)
    task = DataDomeTask(
        step=DataDomeStep.THREE,
        html_b64=encode_text(challenge_page),
        referer=challenge_url,
        user_agent=user_agent,
        external_js_hash=hash_ if cached else None,
        external_js_base64=None if cached else encode_text(script),
    )
    return (await solver.sync_solve(task)).solution


async def _script_cached(solver: SyncSolver, hash_: str) -> bool:
    """Step two: whether the service already caches the script with this hash.

    An answer without ``status`` counts as not cached, which only means the
    script is sent in full.
    """
    answer = (await solver.sync_solve(DataDomeTask(step=DataDomeStep.TWO, hash=hash_))).solution
    return bool(answer.status)


async def _challenge_script(browser: BrowserSession, page: str, challenge_url: str) -> str:
    """Return the challenge script, fetched from the CDN when the page links it."""
    src = external_script_url(page)
    if src is None:
        logger.debug("reading the inline datadome script")
        script = inline_script(page)
        if script is None:
            raise DataDomeError("the challenge page carries no challenge script")
        return script
    logger.debug("fetching the external datadome script %s", src)
    script = await browser.get(src, browser.profile.script(challenge_url))
    if not script.strip():
        raise DataDomeError("the external challenge script is empty")
    return script


async def _submit(browser: BrowserSession, submission: Submission, challenge_url: str) -> str:
    """Hand the answer to DataDome and return its response body."""
    headers = browser.profile.submission(challenge_url, post=submission.is_post)
    if submission.body is None:
        return await browser.get(submission.url, headers)
    return await browser.post(submission.url, headers, submission.body)


def _checked_url(url: str, what: str) -> str:
    """Reject an address the workflow could not request."""
    try:
        parts = urlsplit(url)
    except ValueError as error:
        raise DataDomeError(f"{what} {url!r} is not a valid URL: {error}") from None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise DataDomeError(f"{what} {url!r} is not an http(s) URL")
    return url
