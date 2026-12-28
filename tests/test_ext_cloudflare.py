"""The Cloudflare workflows in ezcapsolver.ext, without the ``cf`` extra.

The workflows themselves have no unit tests: they follow the reference flow,
which changes often. ``ezcapsolver/ext/_cloudflare/README.md`` says how to
check a change.
"""

from __future__ import annotations

import sys
from typing import Any

import pytest

from ezcapsolver import AsyncEzCapSolverClient, EzCaptchaError

from .conftest import CLIENT_KEY

TARGET_URL = "https://example.com/"
#: A page carrying a challenge, so the call cannot end before the workflow loads.
CHALLENGE_PAGE = "<html><script>window._cf_chl_opt={};cf_chl_rt_tk</script></html>"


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
