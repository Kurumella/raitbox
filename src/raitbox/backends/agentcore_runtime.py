"""AgentCore Runtime backend.

Backed by a deployed Bedrock AgentCore *runtime* (an ARM64 container / zip agent
serving ``/invocations`` + ``/ping`` on port 8080). Sessions are pinned by a
caller-generated ``runtimeSessionId`` (>=33 chars).

Command execution uses the one-shot ``invoke_agent_runtime_command`` data-plane
op, which streams ``contentStart``/``contentDelta{stdout,stderr}``/
``contentStop{exitCode,status}`` events. Commands are stateless between calls
(chain with ``&&``). Files are implemented over the shell (``cat``/``base64``),
since Runtime exposes no file API. Interactive PTY is available only on
``AsyncSandbox`` via the ``bedrock-agentcore`` WebSocket shell.

``template`` MUST be an existing ``agentRuntimeArn``. Deploy one with
``raitbox.tooling.deploy_runtime`` (platform V2, session storage, allowed ports)
or the AgentCore CLI.

Optional runtime features RaitBox uses when the runtime has them:

* **Session storage** (or a per-session ``s3BucketMount`` /
  ``capacityProviderVolume``): ``Sandbox.pause()`` stops the session and
  ``Sandbox.resume(id)`` reuses the same ``runtimeSessionId``; files under the
  persistent mount survive. Detected with ``GetAgentRuntime``.
* **Session endpoints** (``allowedPorts``): ``get_host`` / ``get_preview_link``
  return the session URL for a port; requests are SigV4-signed.
* **Instances** (capacity providers): pass ``capacity_provider_id=`` so
  ``kill()`` also deletes the session and its retained EBS volume.
"""

from __future__ import annotations

import base64
import logging
import shlex
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import boto3

from ..core.errors import (
    FileNotFoundException,
    InvalidArgumentException,
    NotSupportedError,
    SandboxException,
)
from ..core.types import CommandResult, EntryInfo, PreviewLink, SandboxInfo, WriteInfo
from .base import Backend

log = logging.getLogger(__name__)

DEFAULT_QUALIFIER = "DEFAULT"
_SESSION_URL_HEADER = "x-amzn-bedrock-agentcore-runtime-session-endpoint-url"
_SESSION_ID_PLACEHOLDER = "{runtimeSessionId}"


def persistent_mount_paths(runtime: dict[str, Any]) -> list[str]:
    """Mount paths of a ``GetAgentRuntime`` description that survive session stop.

    Session storage and capacity-provider volumes are per-session and persist
    across stop/resume. An ``s3BucketMount`` counts only when its prefix contains
    ``{runtimeSessionId}`` — otherwise it is shared by every session.
    """
    paths: list[str] = []
    for fs in runtime.get("filesystemConfigurations") or []:
        for kind in ("sessionStorage", "capacityProviderVolume"):
            if kind in fs:
                paths.append(fs[kind]["mountPath"])
        mount = fs.get("s3BucketMount")
        if mount and _SESSION_ID_PLACEHOLDER in (mount.get("prefix") or ""):
            paths.append(mount["mountPath"])
    return paths


def _runtime_id(runtime_arn: str) -> str:
    return runtime_arn.rsplit("/", 1)[-1]


def _region_of(runtime_arn: str) -> str | None:
    parts = runtime_arn.split(":")
    return parts[3] if len(parts) > 3 and parts[3] else None


def _new_session_id() -> str:
    # runtimeSessionId must be >=33 chars; two hex UUIDs give 64.
    return uuid.uuid4().hex + uuid.uuid4().hex


class AgentCoreRuntimeBackend(Backend):
    name = "agentcore-runtime"

    def __init__(
        self,
        client: Any,
        control_client: Any,
        runtime_arn: str,
        session_id: str,
        qualifier: str,
        timeout: int,
        metadata: dict[str, str] | None = None,
    ) -> None:
        self._client = client
        self._control_client = control_client
        self._runtime_arn = runtime_arn
        self._session_id = session_id
        self._qualifier = qualifier
        self._timeout = timeout
        self._metadata = dict(metadata or {})
        self._killed = False
        self._env_file: str | None = None
        self._shell_client: Any = None
        self._region_name: str | None = None
        self._profile_name: str | None = None
        self._persistent_paths: list[str] | None = None  # None = not yet detected
        self._session_url: str | None = None
        self._capacity_provider_id: str | None = None
        self._paused = False
        self._signer: Any = None
        self._envs: dict[str, str] = {}  # re-exported after a pause wipes /tmp
        self._reseed_env = False

    # -- construction ------------------------------------------------------

    @classmethod
    def open(
        cls,
        *,
        template: str | None,
        timeout: int,
        envs: dict[str, str] | None,
        metadata: dict[str, str] | None,
        region_name: str | None,
        profile_name: str | None,
        client: Any | None = None,
        control_client: Any | None = None,
        shell_client: Any | None = None,
        region_name_shell: str | None = None,
        qualifier: str = DEFAULT_QUALIFIER,
        session_id: str | None = None,
        persistent_paths: list[str] | None = None,
        capacity_provider_id: str | None = None,
        **kwargs: Any,
    ) -> AgentCoreRuntimeBackend:
        if not template:
            raise InvalidArgumentException(
                "agentcore-runtime requires template=<agentRuntimeArn> "
                "(deploy one with raitbox.tooling.deploy_runtime)."
            )
        if client is None:
            session = boto3.Session(profile_name=profile_name, region_name=region_name)
            client = session.client("bedrock-agentcore")
        self = cls(
            client,
            control_client,
            template,
            session_id or _new_session_id(),
            qualifier,
            timeout,
            metadata,
        )
        self._shell_client = shell_client
        self._region_name = region_name or _region_of(template)
        self._profile_name = profile_name
        self._persistent_paths = persistent_paths
        self._capacity_provider_id = capacity_provider_id
        self._env_file = None
        if envs:
            self._seed_env(envs)
        return self

    @classmethod
    def attach(
        cls,
        sandbox_id: str,
        *,
        region_name: str | None = None,
        profile_name: str | None = None,
        client: Any | None = None,
        template: str | None = None,
        qualifier: str = DEFAULT_QUALIFIER,
        timeout: int = 300,
        control_client: Any | None = None,
        persistent_paths: list[str] | None = None,
        capacity_provider_id: str | None = None,
        **kwargs: Any,
    ) -> AgentCoreRuntimeBackend:
        if not template:
            raise InvalidArgumentException(
                "agentcore-runtime connect requires template=<agentRuntimeArn>"
            )
        if client is None:
            session = boto3.Session(profile_name=profile_name, region_name=region_name)
            client = session.client("bedrock-agentcore")
        b = cls(client, control_client, template, sandbox_id, qualifier, timeout)
        b._env_file = None
        b._region_name = region_name or _region_of(template)
        b._profile_name = profile_name
        b._persistent_paths = persistent_paths
        b._capacity_provider_id = capacity_provider_id
        return b

    @classmethod
    def native_resume(
        cls,
        sandbox_id: str,
        *,
        region_name: str | None = None,
        profile_name: str | None = None,
        client: Any | None = None,
        template: str | None = None,
        envs: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> AgentCoreRuntimeBackend | None:
        """Reuse a stopped session's id; ``None`` unless the runtime persists files.

        AgentCore provisions fresh compute on the next call and restores the
        session's persistent mount. Memory, processes and ``/tmp`` (including
        env vars set at create time) are gone — pass ``envs=`` to re-export them.
        """
        if not template:
            return None  # can't inspect the runtime without its ARN
        b = cls.attach(
            sandbox_id,
            region_name=region_name,
            profile_name=profile_name,
            client=client,
            template=template,
            **kwargs,
        )
        if not b.persistent_paths():
            return None  # no persistent mount: fall back to the S3 file snapshot
        if envs:
            b._seed_env(envs)
        return b

    # -- lifecycle ---------------------------------------------------------

    @property
    def sandbox_id(self) -> str:
        return self._session_id

    def _seed_env(self, envs: dict[str, str]) -> None:
        # Persist env for later commands by writing an rc file the helpers source.
        self._envs = dict(envs)
        self._env_file = None  # the write below must not source a missing file
        exports = "\n".join(f"export {k}={shlex.quote(v)}" for k, v in envs.items())
        self.file_write("/tmp/.raitbox_env", exports)
        self._env_file = "/tmp/.raitbox_env"

    def _stop_session(self) -> None:
        try:
            self._client.stop_runtime_session(
                agentRuntimeArn=self._runtime_arn,
                runtimeSessionId=self._session_id,
                qualifier=self._qualifier,
            )
        except Exception as e:
            # AgentCore creates the session lazily on first invoke, so a session
            # that never ran any command has nothing to stop. Treat "not found"
            # as already-stopped rather than failing kill()/context-manager exit.
            if "ResourceNotFoundException" not in type(e).__name__ and "not found" not in str(e):
                raise

    def kill(self) -> bool:
        if self._killed:
            return False
        self._stop_session()
        if self._capacity_provider_id:
            # Instances retain the session's EBS volume after a stop; kill means
            # destroy, so delete the session too (pause() keeps it).
            try:
                self._client.delete_capacity_provider_session(
                    capacityProviderId=self._capacity_provider_id, sessionId=self._session_id
                )
            except Exception as e:
                if "NotFound" not in type(e).__name__ and "not found" not in str(e):
                    raise
        self._killed = True
        return True

    # -- native pause (session storage) ------------------------------------

    def _control(self) -> Any:
        if self._control_client is None:
            session = boto3.Session(profile_name=self._profile_name, region_name=self._region_name)
            self._control_client = session.client("bedrock-agentcore-control")
        return self._control_client

    def persistent_paths(self) -> list[str]:
        """Mount paths that survive pause/resume (detected via ``GetAgentRuntime``).

        Returns ``[]`` when the runtime has no persistent mount or can't be
        described (e.g. no ``bedrock-agentcore:GetAgentRuntime`` permission) —
        pause then falls back to the S3 file snapshot. Pass
        ``persistent_paths=[...]`` to ``Sandbox.create`` to skip detection.
        """
        if self._persistent_paths is None:
            try:
                runtime = self._control().get_agent_runtime(
                    agentRuntimeId=_runtime_id(self._runtime_arn)
                )
            except Exception as e:  # noqa: BLE001 - best-effort: fall back to S3 snapshots
                code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
                definitive = any(k in code for k in ("AccessDenied", "NotFound", "Validation"))
                log.debug("GetAgentRuntime failed (%s); assuming no persistent storage", code or e)
                if definitive:
                    self._persistent_paths = []  # won't change: stop asking
                return []  # transient (throttling, network): retry next time
            self._persistent_paths = persistent_mount_paths(runtime)
        return self._persistent_paths

    def supports_native_pause(self) -> bool:
        return not self._killed and bool(self.persistent_paths())

    def native_pause(self) -> None:
        """Stop the session; its persistent mount is restored on the next call."""
        self._stop_session()
        self._paused = True
        # /tmp (and the env rc file in it) is gone on the next compute.
        self._reseed_env = bool(self._envs)
        self._env_file = None

    def is_running(self) -> bool:
        return not self._killed and not self._paused

    # -- session endpoints (allowedPorts) ----------------------------------

    def _session_endpoint_url(self) -> str:
        if self._session_url is None:
            # The URL arrives as a response header on any session call; the
            # session is created lazily, so make a no-op call to establish it.
            self.run_command("true")
        if self._session_url is None:
            raise NotSupportedError(
                "agentcore-runtime: this runtime returned no session endpoint URL. "
                "Deploy it with allowedPorts (raitbox.tooling.deploy_runtime(..., "
                "allowed_ports=[8080])); session endpoints need a microVM runtime, "
                "not Instances."
            )
        return self._session_url

    def get_host(self, port: int) -> str:
        """Session-endpoint host that routes to ``port`` (must be in allowedPorts).

        Every request to it must be SigV4-signed (``bedrock-agentcore``); use
        :meth:`preview_link` for a signer.
        """
        host = urlsplit(self._session_endpoint_url()).hostname or ""
        return f"{port}--{host}"

    def preview_link(self, port: int, expires_in_minutes: int = 30) -> PreviewLink:
        """URL + SigV4 signer for ``port``. Signatures are per request.

        ``expires_in_minutes`` is ignored: there is no token to expire — each
        request is signed with the caller's current AWS credentials and needs
        ``bedrock-agentcore:InvokeAgentRuntimeProxy``.
        """
        url = f"https://{self.get_host(port)}/"
        if self._signer is None:
            from ._sigv4 import make_signer

            session = boto3.Session(profile_name=self._profile_name, region_name=self._region_name)
            region = self._region_name or session.region_name
            if not region:
                raise InvalidArgumentException("preview_link needs a region (region_name=)")
            self._signer = make_signer(session.get_credentials, region)
        return PreviewLink(url=url, token="", port=port, signer=self._signer)

    def get_info(self) -> SandboxInfo:
        return SandboxInfo(
            sandbox_id=self._session_id,
            template=self._runtime_arn,
            metadata=self._metadata,
            state="running" if not self._killed else "stopped",
        )

    # -- code execution ----------------------------------------------------

    def run_code(
        self,
        code: str,
        language: str = "python",
        envs: dict[str, str] | None = None,
        on_stdout: Callable[[str], None] | None = None,
        on_stderr: Callable[[str], None] | None = None,
        **kwargs: Any,
    ) -> Any:
        from ..core.types import Execution, ExecutionError, Logs, Result

        interp = {"python": "python3", "javascript": "node", "typescript": "ts-node"}.get(language)
        if interp is None:
            raise InvalidArgumentException(f"unsupported language: {language!r}")
        # Feed the code via base64 to avoid quoting issues.
        b64 = base64.b64encode(code.encode()).decode()
        cmd = f"echo {b64} | base64 -d | {interp}"
        result = self.run_command(cmd, envs=envs, on_stdout=on_stdout, on_stderr=on_stderr)
        logs = Logs(
            stdout=[result.stdout] if result.stdout else [],
            stderr=[result.stderr] if result.stderr else [],
        )
        if result.exit_code != 0:
            return Execution(
                results=[],
                logs=logs,
                error=ExecutionError(name="Error", value=result.stderr, traceback=result.stderr),
            )
        results = [Result(text=result.stdout, is_main_result=True)] if result.stdout else []
        return Execution(results=results, logs=logs, error=None)

    def run_command(
        self,
        cmd: str,
        *,
        envs: dict[str, str] | None = None,
        cwd: str | None = None,
        user: str | None = None,
        on_stdout: Callable[[str], None] | None = None,
        on_stderr: Callable[[str], None] | None = None,
        timeout: float | None = None,
    ) -> CommandResult:
        if self._killed:
            raise SandboxException("Sandbox is not running (already killed)")
        if self._reseed_env:
            self._reseed_env = False
            self._paused = False
            self._seed_env(self._envs)  # recreate /tmp/.raitbox_env on the new compute
        parts = []
        if getattr(self, "_env_file", None):
            parts.append(f". {self._env_file}")
        if envs:
            parts.extend(f"export {k}={shlex.quote(v)}" for k, v in envs.items())
        if cwd:
            parts.append(f"cd {shlex.quote(cwd)}")
        parts.append(cmd)
        full = " && ".join(parts)

        body: dict[str, Any] = {"command": f"/bin/bash -c {shlex.quote(full)}"}
        if timeout:
            body["timeout"] = int(timeout)
        resp = self._client.invoke_agent_runtime_command(
            agentRuntimeArn=self._runtime_arn,
            runtimeSessionId=self._session_id,
            qualifier=self._qualifier,
            contentType="application/json",
            accept="application/vnd.amazon.eventstream",
            body=body,
        )
        self._paused = False  # any call resumes a paused session
        if self._session_url is None:
            headers = resp.get("ResponseMetadata", {}).get("HTTPHeaders", {})
            self._session_url = resp.get("sessionEndpointUrl") or headers.get(_SESSION_URL_HEADER)
        stdout_parts: list[str] = []
        stderr_parts: list[str] = []
        exit_code = 0
        for event in resp.get("stream", []):
            chunk = event.get("chunk", event)
            if "contentDelta" in chunk:
                delta = chunk["contentDelta"]
                if delta.get("stdout"):
                    stdout_parts.append(delta["stdout"])
                    if on_stdout:
                        on_stdout(delta["stdout"])
                if delta.get("stderr"):
                    stderr_parts.append(delta["stderr"])
                    if on_stderr:
                        on_stderr(delta["stderr"])
            elif "contentStop" in chunk:
                stop = chunk["contentStop"]
                exit_code = stop.get("exitCode", 0)
                if stop.get("status") == "TIMED_OUT":
                    from ..core.errors import TimeoutException

                    raise TimeoutException(f"command timed out: {cmd!r}")
        return CommandResult(
            stdout="".join(stdout_parts),
            stderr="".join(stderr_parts),
            exit_code=exit_code,
        )

    # -- interactive shell (async, WebSocket) ------------------------------

    def open_shell(self, *, session_id: str | None = None, shell_id: str | None = None):
        """Return the ``bedrock-agentcore`` async shell context manager.

        Usage (through ``AsyncSandbox.open_shell``)::

            async with await sbx.open_shell() as shell:
                await shell.send("ls\\n")
                async for frame in shell:
                    print(frame.text, end="")

        Requires the ``raitbox[runtime]`` extra (the ``bedrock-agentcore`` SDK).
        """
        client = self._shell_client
        if client is None:
            try:
                from bedrock_agentcore.runtime import AgentCoreRuntimeClient
            except ImportError as e:  # pragma: no cover - optional dep
                from ..core.errors import NotSupportedError

                raise NotSupportedError(
                    "Interactive shell needs the 'runtime' extra: pip install 'raitbox[runtime]'"
                ) from e
            client = AgentCoreRuntimeClient(region=self._region_name)
        if self._paused and (session_id or self._session_id) == self._session_id:
            # The shell resumes the session; go through run_command so the
            # sandbox stops counting as paused and env is re-seeded first.
            self.run_command("true")
        return client.open_shell(
            self._runtime_arn,
            session_id=session_id or self._session_id,
            shell_id=shell_id,
        )

    # -- filesystem (over the shell) --------------------------------------

    def file_write(self, path: str, data: str | bytes) -> WriteInfo:
        raw = data.encode() if isinstance(data, str) else data
        b64 = base64.b64encode(raw).decode()
        parent = path.rstrip("/").rpartition("/")[0]
        mkdir = f"mkdir -p {shlex.quote(parent)} && " if parent else ""
        cmd = f"{mkdir}echo {b64} | base64 -d > {shlex.quote(path)}"
        res = self.run_command(cmd)
        if res.exit_code != 0:
            raise SandboxException(f"write failed: {res.stderr}")
        name = path.rstrip("/").rpartition("/")[2]
        return WriteInfo(name=name, type="file", path=path)

    def file_read(self, path: str, format: str = "text") -> str | bytearray:
        res = self.run_command(f"base64 {shlex.quote(path)}")
        if res.exit_code != 0:
            raise FileNotFoundException(f"read failed for {path!r}: {res.stderr}")
        raw = base64.b64decode(res.stdout)
        if format == "text":
            return raw.decode()
        if format in ("bytes", "bytearray"):
            return bytearray(raw)
        raise ValueError(f"unsupported format: {format!r}")

    def file_list(self, path: str = "", depth: int = 1) -> list[EntryInfo]:
        target = path or "."
        # -p appends '/' to directories.
        res = self.run_command(f"ls -1p {shlex.quote(target)}")
        if res.exit_code != 0:
            return []
        entries = []
        for raw in res.stdout.splitlines():
            line = raw.strip()
            if not line:
                continue
            is_dir = line.endswith("/")
            name = line.rstrip("/")
            entries.append(
                EntryInfo(
                    name=name,
                    type="dir" if is_dir else "file",
                    path=f"{path.rstrip('/')}/{name}" if path else name,
                )
            )
        return entries

    def file_remove(self, path: str) -> None:
        res = self.run_command(f"rm -rf {shlex.quote(path)}")
        if res.exit_code != 0:
            raise SandboxException(f"remove failed: {res.stderr}")

    def file_make_dir(self, path: str) -> bool:
        return self.run_command(f"mkdir -p {shlex.quote(path)}").exit_code == 0

    def file_rename(self, old_path: str, new_path: str) -> EntryInfo:
        res = self.run_command(f"mv {shlex.quote(old_path)} {shlex.quote(new_path)}")
        if res.exit_code != 0:
            raise SandboxException(f"rename failed: {res.stderr}")
        name = new_path.rstrip("/").rpartition("/")[2]
        return EntryInfo(name=name, type="file", path=new_path)
