"""LIVE: agentcore-runtime backend against a deployed AgentCore Runtime.

Requires an already-deployed runtime (RaitBox does not provision runtimes)::

    export RAITBOX_IT_RUNTIME_ARN=arn:aws:bedrock-agentcore:REGION:ACCT:runtime/NAME
    AWS_DEFAULT_REGION=us-west-2 pytest -m integration \\
        tests/integration/test_agentcore_runtime_live.py -v
"""

from __future__ import annotations

import pytest

from raitbox import Sandbox

from .conftest import env_or_skip

pytestmark = pytest.mark.integration


@pytest.fixture
def sandbox(region):
    arn = env_or_skip("RAITBOX_IT_RUNTIME_ARN")
    sbx = Sandbox.create(backend="agentcore-runtime", template=arn, region_name=region, timeout=300)
    try:
        yield sbx
    finally:
        sbx.kill()


def test_run_command_streams(sandbox):
    chunks: list[str] = []
    result = sandbox.commands.run("echo hello-runtime", on_stdout=chunks.append)
    assert result.exit_code == 0
    assert "hello-runtime" in result.stdout
    assert "hello-runtime" in "".join(chunks)


def test_files_over_shell(sandbox):
    sandbox.files.write("/tmp/it_runtime.txt", "runtime-payload")
    assert sandbox.files.read("/tmp/it_runtime.txt") == "runtime-payload"


def test_interactive_shell(sandbox):
    """Only runs if the bedrock-agentcore SDK is installed (the 'runtime' extra)."""
    pytest.importorskip("bedrock_agentcore")
    import asyncio

    async def _drive() -> str:
        collected = []
        async with sandbox.open_shell() as shell:
            await shell.send("echo shell-works\n")
            async for frame in shell:
                collected.append(getattr(frame, "text", ""))
                if "shell-works" in "".join(collected):
                    break
        return "".join(collected)

    assert "shell-works" in asyncio.run(_drive())


def test_native_pause_resume_keeps_session_storage(sandbox, region):
    """Needs a runtime with session storage (deploy_runtime's default)."""
    paths = sandbox._backend.persistent_paths()
    if not paths:
        pytest.skip("runtime has no session storage / per-session mount")
    marker = f"{paths[0]}/it_pause.txt"
    sandbox.files.write(marker, "survives")
    sid = sandbox.pause()
    resumed = Sandbox.resume(
        sid, backend="agentcore-runtime", template=sandbox.get_info().template, region_name=region
    )
    assert resumed.sandbox_id == sid
    assert resumed.files.read(marker) == "survives"


def test_session_endpoint_preview(sandbox):
    """Needs a runtime deployed with allowed_ports including 8080."""
    import requests

    from raitbox.core.errors import NotSupportedError

    sandbox.commands.run(
        "cd /tmp && echo ok > index.html && (python3 -m http.server 8081 --bind 0.0.0.0 "
        ">/dev/null 2>&1 &)"
    )
    # Wait until the server answers inside the session (otherwise: 502 PortNotReachable).
    sandbox.commands.run(
        'for i in $(seq 1 30); do python3 -c "import urllib.request; '
        "urllib.request.urlopen('http://127.0.0.1:8081/index.html', timeout=1)\" && exit 0; "
        "sleep 0.5; done; exit 1",
        timeout=30,
    )
    try:
        link = sandbox.get_preview_link(8081)
    except NotSupportedError:
        pytest.skip("runtime has no allowedPorts")
    resp = requests.get(
        link.url + "index.html", headers=link.sign_request(url=link.url + "index.html"), timeout=60
    )
    if resp.status_code == 403 and resp.headers.get("X-Amzn-Bedrock-AgentCore-Runtime-Error"):
        pytest.skip("port 8081 is not in the runtime's allowedPorts")
    assert resp.status_code == 200
    assert resp.text.strip() == "ok"
    # The URL alone must not grant access.
    assert requests.get(link.url + "index.html", timeout=60).status_code in (401, 403)
