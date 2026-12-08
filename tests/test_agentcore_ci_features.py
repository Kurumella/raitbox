"""Newly wired agentcore-ci capabilities: rename/make_dir, list, secrets→commands."""

from __future__ import annotations

from raitbox import Sandbox
from raitbox.backends.agentcore_ci import AgentCoreCodeInterpreterBackend as CI
from tests.conftest import FakeCIClient


def _sbx(client, **kw):
    return Sandbox(backend="agentcore-ci", client=client, **kw)


def test_files_make_dir_and_rename_shell_out():
    client = FakeCIClient()
    sbx = _sbx(client)
    assert sbx.files.make_dir("/work/sub") is True
    info = sbx.files.rename("/work/a.txt", "/work/b.txt")
    assert info.path == "/work/b.txt"
    # Both went through executeCommand as mkdir/mv (quoted).
    assert any(c.startswith("mkdir -p ") and "/work/sub" in c for c in client.cmd_args)
    assert any(
        c.startswith("mv ") and "/work/a.txt" in c and "/work/b.txt" in c for c in client.cmd_args
    )


def test_secrets_reach_shell_commands():
    client = FakeCIClient()
    sbx = _sbx(client, secrets={"API_KEY": "xyz"})
    # Clear the seed-env executeCode noise; run a shell command.
    client.cmd_args.clear()
    sbx.commands.run("printenv API_KEY")
    assert client.cmd_args, "no command was issued"
    assert "API_KEY=xyz" in client.cmd_args[-1]  # secret prefixed onto the shell cmd


def test_per_call_env_overrides_seeded():
    client = FakeCIClient()
    sbx = _sbx(client, secrets={"API_KEY": "seed"})
    client.cmd_args.clear()
    sbx.commands.run("printenv API_KEY", envs={"API_KEY": "override"})
    assert "API_KEY=override" in client.cmd_args[-1]
    assert "API_KEY=seed" not in client.cmd_args[-1]


def test_sandbox_list_uses_code_interpreter_sessions():
    client = FakeCIClient()
    # Start two sessions; kill one so only the live one is listed.
    a = _sbx(client)
    _sbx(client)
    a.kill()
    infos = Sandbox.list(backend="agentcore-ci", client=client)
    ids = [i.sandbox_id for i in infos]
    assert a.sandbox_id not in ids  # killed → not READY
    assert len(ids) == 1 and all(i.state == "READY" for i in infos)


def test_backend_list_running_paginates_and_maps():
    client = FakeCIClient()
    _sbx(client)
    infos = CI.list_running(client=client)
    assert infos and infos[0].template == "aws.codeinterpreter.v1"
    assert infos[0].state == "READY"


class _MountedCI(FakeCIClient):
    """writeFiles/readFiles reject paths outside the workspace (live behaviour);
    executeCode really runs the generated Python, so the fallback is exercised."""

    def _reject(self) -> list[dict]:
        text = "Invalid file path: potential path traversal detected"
        return [{"result": {"content": [{"type": "text", "text": text}], "isError": True}}]

    def _op_writeFiles(self, args: dict) -> list[dict]:
        return self._reject()

    def _op_readFiles(self, args: dict) -> list[dict]:
        return self._reject()

    def _op_executeCode(self, args: dict) -> list[dict]:
        import contextlib
        import io
        import traceback

        self.code_args.append(args)
        out, err, code = io.StringIO(), "", 0
        try:
            with contextlib.redirect_stdout(out):
                exec(args["code"], {})
        except Exception:
            err, code = traceback.format_exc(), 1
        structured = {"stdout": out.getvalue().rstrip("\n"), "stderr": err, "exitCode": code}
        return [{"result": {"content": [], "structuredContent": structured, "isError": bool(code)}}]


def test_files_outside_workspace_fall_back_to_code(tmp_path):
    sbx = _sbx(_MountedCI())
    target = str(tmp_path / "mnt" / "data" / "hello.txt")
    sbx.files.write(target, "hi from a mount\n")
    assert (tmp_path / "mnt" / "data" / "hello.txt").read_text() == "hi from a mount\n"
    assert sbx.files.read(target) == "hi from a mount\n"
    blob = bytes(range(256))
    sbx.files.write(target, blob)
    assert sbx.files.read(target, format="bytes") == bytearray(blob)


def test_files_outside_workspace_missing_raises(tmp_path):
    import pytest

    from raitbox.core.errors import FileNotFoundException

    sbx = _sbx(_MountedCI())
    with pytest.raises(FileNotFoundException):
        sbx.files.read(str(tmp_path / "nope.txt"))
