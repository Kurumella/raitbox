"""AgentCore Browser backend: a managed browser driven by ``sandbox.computer_use``.

An AgentCore Browser session is a managed, isolated Chromium. ``InvokeBrowser``
gives OS-level control of it: mouse, keyboard and screenshots, including print
dialogs, context menus and JavaScript alerts that CDP can't reach. This backend
maps RaitBox's ``computer_use`` namespace onto it, so the computer-use loop that
drives a ``microvm`` desktop also drives a managed browser, with no image to
build.

There is no shell or filesystem: ``commands``, ``files`` and ``run_code`` raise
``NotSupportedError``. For DOM-level automation, connect Playwright/CDP to
``automation_stream_endpoint`` (SigV4-signed WebSocket; see the
``bedrock-agentcore`` SDK's browser client).

``template`` picks the browser id (default ``aws.browser.v1``).
"""

from __future__ import annotations

import base64
import uuid
from collections.abc import Callable
from typing import Any

import boto3

from ..core.errors import InvalidArgumentException, NotSupportedError, SandboxException
from ..core.types import CommandResult, EntryInfo, SandboxInfo, WriteInfo
from .agentcore_ci import certificate_locations, filesystem_configurations
from .base import Backend

DEFAULT_IDENTIFIER = "aws.browser.v1"
_BUTTONS = {1: "LEFT", 2: "MIDDLE", 3: "RIGHT"}
_SCROLL_STEP = 100  # pixels per "notch" of computer_use.mouse.scroll(amount=...)
_NO_SHELL = (
    "agentcore-browser is a managed browser with no shell or filesystem; drive it "
    "with sandbox.computer_use, or use the microvm backend for a full desktop."
)


class AgentCoreBrowserBackend(Backend):
    name = "agentcore-browser"

    def __init__(
        self,
        client: Any,
        identifier: str,
        session_id: str,
        viewport: tuple[int, int],
        streams: dict[str, Any] | None = None,
        metadata: dict[str, str] | None = None,
    ) -> None:
        self._client = client
        self._identifier = identifier
        self._session_id = session_id
        self._width, self._height = viewport
        self._streams = streams or {}
        self._metadata = dict(metadata or {})
        self._alive = True
        # InvokeBrowser has no "where is the cursor" query; track it ourselves.
        self._cursor = (self._width // 2, self._height // 2)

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
        viewport: tuple[int, int] = (1280, 800),
        volume_mounts: list[Any] | None = None,
        certificates: list[str] | None = None,
        profile_identifier: str | None = None,
        **kwargs: Any,
    ) -> AgentCoreBrowserBackend:
        if envs:
            raise InvalidArgumentException("agentcore-browser has no process env to set (envs=)")
        width, height = viewport
        params: dict[str, Any] = {
            "browserIdentifier": template or DEFAULT_IDENTIFIER,
            "name": f"raitbox-{uuid.uuid4().hex[:8]}",
            "sessionTimeoutSeconds": timeout,
            "viewPort": {"width": width, "height": height},
        }
        if volume_mounts:
            params["filesystemConfigurations"] = filesystem_configurations(volume_mounts)
        if certificates:
            params["certificates"] = certificate_locations(certificates)
        if profile_identifier:
            # A saved browser profile (cookies, local storage) to start from.
            params["profileConfiguration"] = {"profileIdentifier": profile_identifier}
        client = client or cls._make_client(region_name, profile_name)
        resp = client.start_browser_session(**params)
        return cls(
            client,
            resp.get("browserIdentifier", params["browserIdentifier"]),
            resp["sessionId"],
            (width, height),
            resp.get("streams"),
            metadata,
        )

    @classmethod
    def attach(
        cls,
        sandbox_id: str,
        *,
        region_name: str | None = None,
        profile_name: str | None = None,
        client: Any | None = None,
        template: str | None = None,
        viewport: tuple[int, int] = (1280, 800),
        **kwargs: Any,
    ) -> AgentCoreBrowserBackend:
        client = client or cls._make_client(region_name, profile_name)
        return cls(client, template or DEFAULT_IDENTIFIER, sandbox_id, viewport)

    @classmethod
    def list_running(
        cls,
        *,
        region_name: str | None = None,
        profile_name: str | None = None,
        client: Any | None = None,
        template: str | None = None,
        **kwargs: Any,
    ) -> list[SandboxInfo]:
        client = client or cls._make_client(region_name, profile_name)
        identifier = template or DEFAULT_IDENTIFIER
        infos: list[SandboxInfo] = []
        token: str | None = None
        while True:
            params: dict[str, Any] = {"browserIdentifier": identifier, "status": "READY"}
            if token:
                params["nextToken"] = token
            page = client.list_browser_sessions(**params)
            infos += [
                SandboxInfo(
                    sandbox_id=s["sessionId"],
                    template=s.get("browserIdentifier", identifier),
                    state=s.get("status"),
                )
                for s in page.get("items", [])
            ]
            token = page.get("nextToken")
            if not token:
                return infos

    @staticmethod
    def _make_client(region_name: str | None, profile_name: str | None) -> Any:
        session = boto3.Session(profile_name=profile_name, region_name=region_name)
        return session.client("bedrock-agentcore")

    # -- lifecycle ---------------------------------------------------------

    @property
    def sandbox_id(self) -> str:
        return self._session_id

    @property
    def automation_stream_endpoint(self) -> str | None:
        """CDP WebSocket endpoint for Playwright/Puppeteer (requests need SigV4)."""
        return (self._streams.get("automationStream") or {}).get("streamEndpoint")

    @property
    def live_view_endpoint(self) -> str | None:
        """Live-view stream endpoint for watching the session."""
        return (self._streams.get("liveViewStream") or {}).get("streamEndpoint")

    def kill(self) -> bool:
        if not self._alive:
            return False
        try:
            self._client.stop_browser_session(
                browserIdentifier=self._identifier, sessionId=self._session_id
            )
        except Exception as e:
            # A session past its timeout is already gone; that's "stopped".
            code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
            if "NotFound" not in code and "NotFound" not in type(e).__name__:
                raise
        self._alive = False
        return True

    def is_running(self) -> bool:
        return self._alive

    def get_info(self) -> SandboxInfo:
        metadata = dict(self._metadata)
        if self.automation_stream_endpoint:
            metadata["automation_stream_endpoint"] = self.automation_stream_endpoint
        if self.live_view_endpoint:
            metadata["live_view_endpoint"] = self.live_view_endpoint
        return SandboxInfo(
            sandbox_id=self._session_id,
            template=self._identifier,
            metadata=metadata,
            state="running" if self._alive else "stopped",
        )

    # -- computer use ------------------------------------------------------

    def _invoke(self, action: dict[str, Any]) -> dict[str, Any]:
        if not self._alive:
            raise SandboxException("Browser session is not running (already killed)")
        resp = self._client.invoke_browser(
            browserIdentifier=self._identifier, sessionId=self._session_id, action=action
        )
        (kind,) = action
        result = (resp.get("result") or {}).get(kind) or {}
        if result.get("status") == "FAILED":
            raise SandboxException(f"browser {kind} failed: {result.get('error', 'unknown')}")
        return result

    def computer_use(self, action: str, params: dict[str, Any]) -> Any:
        handler: Callable[[dict[str, Any]], Any] | None = getattr(
            self, "_cu_" + action.replace(".", "_"), None
        )
        if handler is None:
            raise NotSupportedError(f"agentcore-browser: computer_use action {action!r}")
        return handler(params)

    # The managed browser is always on: start/stop/status report, not toggle.
    def _cu_start(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"running": self._alive, "display": "agentcore-browser"}

    def _cu_status(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._cu_start(params)

    def _cu_stop(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"running": self._alive}

    def _cu_screenshot(self, params: dict[str, Any]) -> dict[str, Any]:
        data = self._invoke({"screenshot": {"format": "PNG"}}).get("data") or b""
        raw = data if isinstance(data, (bytes, bytearray)) else base64.b64decode(data)
        return {"png": base64.b64encode(raw).decode()}

    def _cu_display_info(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"width": self._width, "height": self._height, "display": "agentcore-browser"}

    def _cu_mouse_move(self, params: dict[str, Any]) -> dict[str, Any]:
        x, y = int(params["x"]), int(params["y"])
        self._invoke({"mouseMove": {"x": x, "y": y}})
        self._cursor = (x, y)
        return {"x": x, "y": y}

    def _cu_mouse_click(self, params: dict[str, Any]) -> dict[str, Any]:
        x, y = int(params.get("x", self._cursor[0])), int(params.get("y", self._cursor[1]))
        button = _BUTTONS.get(int(params.get("button", 1)), "LEFT")
        clicks = 2 if params.get("double") else 1
        self._invoke({"mouseClick": {"x": x, "y": y, "button": button, "clickCount": clicks}})
        self._cursor = (x, y)
        return {"ok": True}

    def _cu_mouse_scroll(self, params: dict[str, Any]) -> dict[str, Any]:
        amount = int(params.get("amount", 1)) * _SCROLL_STEP
        dx, dy = {
            "up": (0, -amount),
            "down": (0, amount),
            "left": (-amount, 0),
            "right": (amount, 0),
        }.get(params.get("direction", "up"), (0, -amount))
        x, y = self._cursor
        # InvokeBrowser bounds each scroll delta to +/-1000 px.
        self._invoke(
            {
                "mouseScroll": {
                    "x": x,
                    "y": y,
                    "deltaX": max(-1000, min(1000, dx)),
                    "deltaY": max(-1000, min(1000, dy)),
                }
            }
        )
        return {"ok": True}

    def _cu_mouse_position(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"x": self._cursor[0], "y": self._cursor[1]}

    def _cu_keyboard_type(self, params: dict[str, Any]) -> dict[str, Any]:
        self._invoke({"keyType": {"text": params["text"]}})
        return {"ok": True}

    def _cu_keyboard_press(self, params: dict[str, Any]) -> dict[str, Any]:
        modifiers = list(params.get("modifiers") or [])
        if modifiers:
            self._invoke({"keyShortcut": {"keys": [*modifiers, params["key"]]}})
        else:
            self._invoke({"keyPress": {"key": params["key"]}})
        return {"ok": True}

    # -- no shell / filesystem ---------------------------------------------

    def run_command(self, cmd: str, **kwargs: Any) -> CommandResult:
        raise NotSupportedError(_NO_SHELL)

    def file_read(self, path: str, format: str = "text") -> str | bytearray:
        raise NotSupportedError(_NO_SHELL)

    def file_write(self, path: str, data: str | bytes) -> WriteInfo:
        raise NotSupportedError(_NO_SHELL)

    def file_list(self, path: str = "", depth: int = 1) -> list[EntryInfo]:
        raise NotSupportedError(_NO_SHELL)

    def file_remove(self, path: str) -> None:
        raise NotSupportedError(_NO_SHELL)
