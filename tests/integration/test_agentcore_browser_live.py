"""LIVE: agentcore-browser backend against the managed AgentCore Browser.

    export RAITBOX_IT_BROWSER=1
    AWS_DEFAULT_REGION=us-west-2 pytest -m integration \\
        tests/integration/test_agentcore_browser_live.py -v
"""

from __future__ import annotations

import pytest

from raitbox import Sandbox

from .conftest import env_or_skip

pytestmark = pytest.mark.integration


def test_computer_use_on_managed_browser(region):
    env_or_skip("RAITBOX_IT_BROWSER")
    sbx = Sandbox.create(backend="agentcore-browser", region_name=region, timeout=300)
    try:
        cu = sbx.computer_use
        cu.mouse.move(100, 100)
        cu.keyboard.type("raitbox")
        png = cu.screenshot.take()
        assert png[:4] == b"\x89PNG"
        assert sbx.get_info().metadata.get("automation_stream_endpoint")
    finally:
        sbx.kill()
