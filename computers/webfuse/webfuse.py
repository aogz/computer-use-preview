# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Webfuse Session MCP Server backed Computer.

Unlike the Browserbase environment (which is a thin subclass of the local
Playwright environment connecting over CDP), Webfuse does not expose a CDP
endpoint. Instead it exposes its vision-based Automation API over the Model
Context Protocol (MCP) via the Session MCP Server. This class therefore
implements the ``Computer`` interface directly, translating each computer-use
action into an MCP tool call against a live Webfuse Session.

The Automation API is coordinate + screenshot based (``act.click([x, y])`` and
``see.guiSnapshot()``), which lines up well with the ``Computer`` contract.
A few low-level primitives are not exposed by the Session MCP Server; these are
emulated on a best-effort basis and documented inline (see ``_warn_once``).

References:
  - https://webfuse.com/docs/docs/5-automation/7-session-mcp-server
  - https://webfuse.com/docs/docs/5-automation/1-automation-api
"""
import asyncio
import base64
import concurrent.futures
import json
import os
import threading
import time
from contextlib import AsyncExitStack
from datetime import timedelta
from io import BytesIO
from typing import Literal, Optional

import httpx
import termcolor
from PIL import Image
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from ..computer import Computer, EnvState

# Session MCP connections are hard-closed after 3 minutes; proactively
# reconnect before then so long agent runs keep working.
_RECONNECT_AFTER_SECONDS = 150

# Tool-level errors that are races rather than real failures: a command issued
# while the page happens to be navigating. The server asks the client to retry.
_TRANSIENT_TOOL_ERRORS = (
    "page reloaded while the command was running",
    "please retry",
)
_TRANSIENT_TOOL_RETRIES = 3

# Name of the custom MCP tool that reports the session screen size. It is not a
# built-in tool; it is registered by the bundled screen_size_extension (see
# computers/webfuse/screen_size_extension/). When the extension is not installed
# the provider falls back to the screenshot's pixel dimensions.
_SCREEN_SIZE_TOOL = "get_screen_size"

# Maps the model's key vocabulary onto ``KeyboardEvent.key`` names expected by
# the Automation API's act.keyPress. Single printable characters are passed
# through unchanged (preserving case).
_KEY_MAP = {
    "enter": "Enter",
    "return": "Enter",
    "tab": "Tab",
    "backspace": "Backspace",
    "delete": "Delete",
    "insert": "Insert",
    "escape": "Escape",
    "esc": "Escape",
    "space": " ",
    "up": "ArrowUp",
    "down": "ArrowDown",
    "left": "ArrowLeft",
    "right": "ArrowRight",
    "arrowup": "ArrowUp",
    "arrowdown": "ArrowDown",
    "arrowleft": "ArrowLeft",
    "arrowright": "ArrowRight",
    "pageup": "PageUp",
    "pagedown": "PageDown",
    "home": "Home",
    "end": "End",
    **{f"f{i}": f"F{i}" for i in range(1, 13)},
}

# Modifier key aliases -> the act.keyPress option that holds them down.
_MODIFIERS = {
    "control": "ctrlKey",
    "ctrl": "ctrlKey",
    "alt": "altKey",
    "option": "altKey",
    "shift": "shiftKey",
    "meta": "metaKey",
    "command": "metaKey",
    "cmd": "metaKey",
    "super": "metaKey",
    "win": "metaKey",
}


class WebfuseComputer(Computer):
    """Drives a live Webfuse Session through the Session MCP Server."""

    def __init__(
        self,
        screen_size: tuple[int, int],
        initial_url: str = "https://www.google.com",
        search_engine_url: str = "https://www.google.com",
        session_id: Optional[str] = None,
    ):
        self._initial_url = initial_url
        self._screen_size = screen_size
        self._search_engine_url = search_engine_url

        # Dynamic screen size, in CSS pixels. The agent uses screen_size() to
        # denormalize the model's 0-1000 coordinates into a value passed
        # straight to the Automation API as an '[x,y]' target, and that target
        # is interpreted in CSS pixels. So this must track the CSS *viewport*,
        # not the pixel dimensions of the GUI snapshot: those differ both by the
        # session's devicePixelRatio and by the session UI chrome the snapshot
        # includes (e.g. a 1815x975 viewport plus a 40 CSS px topbar snapshots
        # at 2268x1268 at dpr 1.25). Denormalizing against the raw frame scales
        # every coordinate up by the dpr and shifts it down by the chrome,
        # landing clicks progressively further right and further down than
        # intended. _to_page_frame removes both discrepancies.
        #
        # Seeded from the constructor value, then established from the custom
        # get_screen_size MCP tool at connect.
        self._last_size = screen_size

        # CSS viewport as reported by get_screen_size, or None when the
        # screen_size_extension is not installed in the Space.
        self._viewport_size: Optional[tuple[int, int]] = None

        # Pixel dimensions of the most recent raw GUI snapshot. dpr is stable
        # for a session, so a change here means the viewport itself changed and
        # the CSS size needs re-establishing.
        self._last_raw_size: Optional[tuple[int, int]] = None

        # Height in device pixels of the session UI chrome captured above the
        # page origin, tracked only so the crop is logged when it changes. It is
        # not stable across a run: the topbar appears once a second tab exists.
        self._chrome_px: Optional[int] = None

        # Set once get_screen_size is found to be missing, so the per-frame
        # viewport read does not keep paying for a tool that is not installed.
        self._screen_size_tool_missing = False

        # Config from the environment.
        self._automation_key = os.environ["WEBFUSE_AUTOMATION_KEY"]
        self._mcp_url = os.environ.get(
            "WEBFUSE_MCP_URL", "https://session-mcp.webfuse.com/mcp"
        )
        # An explicit session_id argument takes precedence over the env var.
        self._session_id = (
            session_id or os.environ.get("WEBFUSE_SESSION_ID", "")
        ).strip()
        self._rest_key = os.environ.get("WEBFUSE_REST_API_KEY", "").strip()
        self._space_slug = os.environ.get("WEBFUSE_SPACE_SLUG", "").strip()
        self._space_id = os.environ.get("WEBFUSE_SPACE_ID", "").strip()
        self._api_base = os.environ.get(
            "WEBFUSE_API_BASE", "https://webfuse.com"
        ).rstrip("/")

        # MCP connection state. The connection lives entirely inside a single
        # "serve" task on the background event loop; all opens, calls, reconnects
        # and closes happen in that one task. This matters because the MCP/anyio
        # streams use task-scoped cancel scopes that must be exited from the same
        # task that entered them. Callers on other threads hand work to the serve
        # task through a queue and block on a concurrent.futures.Future.
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._cmd_queue: Optional[asyncio.Queue] = None
        self._ready = threading.Event()
        self._stack: Optional[AsyncExitStack] = None
        self._mcp: Optional[ClientSession] = None
        self._connected_at = 0.0
        self._created_session = False

        # Last pointer coordinate. The Session MCP Server can't resolve the
        # ':focus' pseudo-selector, so coordinate-free actions (type_text,
        # press_key, Enter after typing) target the most recently used point
        # instead — the element the model just clicked/typed into.
        self._last_pointer: Optional[tuple[int, int]] = None

        # Client-side history stack powering go_back / go_forward, since the
        # Session MCP Server exposes navigate() but no history navigation.
        self._history: list[str] = []
        self._hist_idx = -1

        self._warned: set[str] = set()

    # -- Lifecycle -----------------------------------------------------------

    def __enter__(self):
        print("Creating session...")
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self._serve(), self._loop)
        if not self._ready.wait(timeout=30):
            raise RuntimeError("Webfuse background loop failed to start.")

        if not self._session_id:
            self._session_id = self._create_session()
            self._created_session = True

        self._request("__connect__")

        termcolor.cprint(
            f"Connected to Webfuse session {self._session_id} "
            f"via {self._mcp_url}",
            color="green",
            attrs=["bold"],
        )

        # A freshly created session needs a moment before its virtual tab is
        # active; tool calls fail with "no active tab" until then.
        self._wait_until_ready()

        # Establish the real, dynamic screen size up front via the custom MCP
        # tool, rather than trusting the size passed to the constructor.
        self._fetch_screen_size()

        self.navigate(self._initial_url)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            self._request("__close__", timeout=10)
        except Exception:
            pass

        if self._created_session:
            self._end_session()

        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)
            if self._thread is not None:
                self._thread.join(timeout=5)

    # -- REST session management --------------------------------------------

    def _create_session(self) -> str:
        if not (self._rest_key and self._space_slug):
            raise ValueError(
                "To create a Webfuse session, set WEBFUSE_REST_API_KEY and "
                "WEBFUSE_SPACE_SLUG, or provide an existing WEBFUSE_SESSION_ID."
            )
        url = f"{self._api_base}/+{self._space_slug}/"
        resp = httpx.post(
            url,
            headers={"Authorization": f"Token {self._rest_key}"},
            json={"metadata": {"source": "gemini-computer-use"}},
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()["session_id"]

    def _end_session(self):
        if not self._space_id:
            termcolor.cprint(
                "WEBFUSE_SPACE_ID not set; leaving session running.",
                color="yellow",
            )
            return
        url = (
            f"{self._api_base}/api/spaces/{self._space_id}"
            f"/sessions/{self._session_id}/end/"
        )
        try:
            httpx.post(
                url,
                headers={"Authorization": f"Token {self._rest_key}"},
                json={"session_id": self._session_id},
                timeout=30,
            )
        except Exception as e:
            termcolor.cprint(f"Failed to end session: {e}", color="yellow")

    def _wait_until_ready(self, timeout: float = 30.0):
        """Block until the session has an active tab that can accept tool calls.

        A just-created session spins up its virtual tab asynchronously; until it
        is ready, tool calls fail with "no active tab" / "session not ready".
        Poll a cheap tool (pageInfo) until it succeeds. For a session that is
        already live (e.g. one opened in a browser and passed in), the first
        poll succeeds immediately.
        """
        deadline = time.monotonic() + timeout
        while True:
            try:
                self._tool("pageInfo")
                return
            except RuntimeError as e:
                message = str(e).lower()
                transient = (
                    "no active tab" in message
                    or "not ready" in message
                    or "session not found" in message
                )
                if transient and time.monotonic() < deadline:
                    time.sleep(1.0)
                    continue
                if transient:
                    raise RuntimeError(
                        f"Webfuse session {self._session_id} has no active tab "
                        f"after {timeout:.0f}s. The Session MCP Server acts on "
                        "the active tab's owner, so the session needs an open "
                        "tab: either open the session in a browser and pass its "
                        "WEBFUSE_SESSION_ID / --session_id, or configure a Start "
                        "Page on the Space so a tab opens automatically."
                    ) from e
                raise

    # -- MCP plumbing --------------------------------------------------------

    async def _serve(self):
        """Single owner task for the MCP connection.

        Processes commands from ``_cmd_queue`` sequentially so that every
        open/call/reconnect/close runs in this one task, satisfying anyio's
        same-task requirement for the underlying cancel scopes.
        """
        self._cmd_queue = asyncio.Queue()
        self._ready.set()
        while True:
            name, args, future = await self._cmd_queue.get()
            if future.cancelled():
                continue
            try:
                if name == "__connect__":
                    await self._aconnect()
                    future.set_result(None)
                elif name == "__close__":
                    await self._aclose()
                    future.set_result(None)
                    break
                else:
                    future.set_result(await self._acall(name, args))
            except Exception as e:  # noqa: BLE001 - marshal to the caller
                future.set_exception(e)

    def _request(self, name: str, args: Optional[dict] = None, timeout: float = 60):
        """Hand a command to the serve task and block for its result."""
        future: concurrent.futures.Future = concurrent.futures.Future()
        self._loop.call_soon_threadsafe(
            lambda: self._cmd_queue.put_nowait((name, args, future))
        )
        return future.result(timeout=timeout)

    async def _aclose(self):
        if self._stack is not None:
            try:
                await self._stack.aclose()
            finally:
                self._stack = None
                self._mcp = None

    async def _aconnect(self):
        self._stack = AsyncExitStack()
        read, write, _ = await self._stack.enter_async_context(
            streamablehttp_client(
                self._mcp_url,
                headers={"Authorization": f"Bearer {self._automation_key}"},
                timeout=timedelta(seconds=30),
            )
        )
        self._mcp = await self._stack.enter_async_context(ClientSession(read, write))
        await self._mcp.initialize()
        self._connected_at = time.monotonic()

    async def _areconnect(self):
        try:
            await self._aclose()
        except Exception:
            pass
        await self._aconnect()

    async def _acall(self, name: str, args: dict):
        if time.monotonic() - self._connected_at > _RECONNECT_AFTER_SECONDS:
            await self._areconnect()
        try:
            return await self._mcp.call_tool(name, args)
        except Exception:
            # Most likely the 3-minute connection cap or a transient network
            # error: reconnect once and retry.
            await self._areconnect()
            return await self._mcp.call_tool(name, args)

    def _tool(self, name: str, **kwargs):
        """Call an MCP tool on the bound session, raising on tool errors.

        Retries the handful of errors that signal a race with an in-flight
        navigation rather than a real failure -- typing into a field and
        pressing Enter, for instance, submits the page, and the follow-up
        screenshot can arrive mid-reload.
        """
        args = {"session_id": self._session_id, **kwargs}
        for attempt in range(_TRANSIENT_TOOL_RETRIES + 1):
            result = self._request(name, args)
            if not getattr(result, "isError", False):
                return result
            message = self._text(result)
            lowered = message.lower()
            transient = any(m in lowered for m in _TRANSIENT_TOOL_ERRORS)
            if transient and attempt < _TRANSIENT_TOOL_RETRIES:
                time.sleep(0.5 * (attempt + 1))
                continue
            raise RuntimeError(f"Webfuse tool {name} failed: {message}")

    @staticmethod
    def _text(result) -> str:
        parts = []
        for item in getattr(result, "content", []) or []:
            if getattr(item, "type", None) == "text":
                parts.append(item.text)
        return "\n".join(parts)

    def _warn_once(self, key: str, message: str):
        if key not in self._warned:
            self._warned.add(key)
            termcolor.cprint(f"[webfuse] {message}", color="yellow")

    # -- Perception ----------------------------------------------------------

    def current_state(self) -> EnvState:
        # Webfuse buffers perception while the page is shifting, so a short
        # settle is usually enough.
        time.sleep(0.3)
        screenshot = self._screenshot_png()
        url = self._current_url()
        self._record_url(url)
        return EnvState(screenshot=screenshot, url=url)

    def _screenshot_png(self) -> bytes:
        result = self._tool("see_guiSnapshot", quality=0.6)
        raw = self._decode_image(result)
        image = Image.open(BytesIO(raw))

        # The snapshot is captured in device pixels and includes the session UI
        # chrome, while '[x,y]' targets are CSS pixels measured from the page
        # origin. Reconcile the two so the model normalizes against exactly the
        # space Webfuse actuates in (see _to_page_frame).
        #
        # The viewport is re-read every frame rather than only when the snapshot
        # dimensions change, because the two are independent: the session UI
        # topbar appears as soon as a second tab exists, which shrinks the page
        # viewport while the snapshot stays exactly the same size. Anything that
        # cached the viewport across frames would keep cropping the wrong amount
        # for the rest of the run.
        self._fetch_screen_size()
        self._last_raw_size = image.size

        image = self._to_page_frame(image)

        self._last_size = image.size
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGB")
        out = BytesIO()
        image.save(out, format="PNG")
        return out.getvalue()

    def _to_page_frame(self, image: "Image.Image") -> "Image.Image":
        """Convert a raw GUI snapshot into the page's own CSS-pixel frame.

        A snapshot differs from the coordinate space of an '[x,y]' target in two
        ways, and both have to be undone or every click lands off target:

        1. Scale. The snapshot is in device pixels, targets are in CSS pixels,
           so they differ by the session's devicePixelRatio.
        2. Origin. The snapshot also captures the Webfuse session UI chrome
           (the topbar), which sits *above* the page's origin. Page y=0 is the
           first row below that chrome, not the top of the image.

        Both are derived from the reported viewport rather than hardcoded, since
        dpr and the chrome height vary by session and can change mid-run. The
        chrome is full width, so the horizontal scale gives a clean dpr; what
        the snapshot covers vertically beyond the viewport is the chrome.

        Cropping the chrome away also stops the model from trying to click
        Webfuse's own UI, which is not addressable through the Automation API.
        """
        if not self._viewport_size:
            return image

        view_w, view_h = self._viewport_size
        raw_w, raw_h = image.size
        if view_w <= 0 or view_h <= 0 or raw_w <= 0:
            return image

        dpr = raw_w / view_w
        chrome_px = int(round(raw_h - view_h * dpr))
        # Guard against a bogus viewport reading cropping away the whole page.
        croppable = 0 < chrome_px < raw_h // 2
        effective = chrome_px if croppable else 0
        if effective != self._chrome_px:
            termcolor.cprint(
                f"[webfuse] session UI chrome above the page origin: "
                f"{self._chrome_px}px -> {effective}px (dpr={dpr:.4f})",
                color="cyan",
            )
            self._chrome_px = effective
        if croppable:
            image = image.crop((0, chrome_px, raw_w, raw_h))

        if image.size != self._viewport_size:
            image = image.resize(self._viewport_size, Image.LANCZOS)
        return image

    def _fetch_screen_size(self):
        """Establish the CSS viewport from the custom get_screen_size MCP tool.

        The CSS viewport is what '[x,y]' targets are measured in, so this is the
        size screenshots are scaled to and coordinates are denormalized against.

        Called before every frame, since the viewport changes whenever the
        session UI chrome appears or disappears (opening a second tab shows the
        topbar) or the user resizes their window.

        The tool only exists when the screen_size_extension is installed in the
        Space. Without it the dpr cannot be determined, so the provider falls
        back to the snapshot's own pixel dimensions -- which is correct only at
        dpr 1 with no chrome, and misaims clicks otherwise. Hence the loud
        warning, and the flag that stops us re-probing a tool that is not there.
        """
        if self._screen_size_tool_missing:
            return
        try:
            result = self._tool(_SCREEN_SIZE_TOOL)
            data = json.loads(self._text(result))
            width, height = int(data["width"]), int(data["height"])
            if width > 0 and height > 0:
                if self._viewport_size and self._viewport_size != (width, height):
                    termcolor.cprint(
                        f"[webfuse] CSS viewport changed: {self._viewport_size} "
                        f"-> {(width, height)}",
                        color="cyan",
                    )
                self._viewport_size = (width, height)
                self._last_size = (width, height)
        except Exception as e:  # noqa: BLE001 - optional, degrade gracefully
            self._screen_size_tool_missing = True
            self._warn_once(
                "screen_size_tool",
                f"custom '{_SCREEN_SIZE_TOOL}' MCP tool unavailable, so the CSS "
                "viewport is unknown and snapshot pixel dimensions are used "
                "instead. On a session whose devicePixelRatio is not 1 this "
                "scales every coordinate by the dpr and clicks will land off "
                "target. Install computers/webfuse/screen_size_extension in the "
                f"Space to fix this. ({e})",
            )

    @staticmethod
    def _decode_image(result) -> bytes:
        """Extract raw image bytes from a see_guiSnapshot result.

        The GUI snapshot is Base64 (WebP); depending on the server it arrives
        as an MCP image content block or as text. Handle both.
        """
        for item in getattr(result, "content", []) or []:
            kind = getattr(item, "type", None)
            if kind == "image":
                return base64.b64decode(item.data)
            if kind == "text":
                text = item.text.strip()
                if text.startswith("data:"):
                    text = text.split(",", 1)[1]
                return base64.b64decode(text)
        raise RuntimeError("see_guiSnapshot returned no image content")

    def _current_url(self) -> str:
        try:
            info = self._tool("pageInfo")
            data = json.loads(self._text(info))
            if isinstance(data, dict) and data.get("url"):
                return data["url"]
        except Exception:
            pass
        # Fall back to the last known URL from the history stack.
        if 0 <= self._hist_idx < len(self._history):
            return self._history[self._hist_idx]
        return ""

    def screen_size(self) -> tuple[int, int]:
        return self._last_size

    # -- History (client-side, powers go_back / go_forward) ------------------

    def _record_url(self, url: str):
        if not url:
            return
        if 0 <= self._hist_idx < len(self._history) and self._history[self._hist_idx] == url:
            return  # No change (e.g. we just navigated here via back/forward).
        del self._history[self._hist_idx + 1 :]
        self._history.append(url)
        self._hist_idx = len(self._history) - 1

    def go_back(self) -> EnvState:
        if self._hist_idx > 0:
            self._hist_idx -= 1
            self._tool("navigate", url=self._history[self._hist_idx])
        return self.current_state()

    def go_forward(self) -> EnvState:
        if self._hist_idx < len(self._history) - 1:
            self._hist_idx += 1
            self._tool("navigate", url=self._history[self._hist_idx])
        return self.current_state()

    # -- Navigation ----------------------------------------------------------

    def open_web_browser(self) -> EnvState:
        return self.current_state()

    def navigate(self, url: str) -> EnvState:
        normalized_url = url
        if not normalized_url.startswith(("http://", "https://")):
            normalized_url = "https://" + normalized_url
        self._tool("navigate", url=normalized_url)
        return self.current_state()

    def search(self) -> EnvState:
        return self.navigate(self._search_engine_url)

    # -- Pointer actions -----------------------------------------------------

    @staticmethod
    def _point(x: int, y: int) -> str:
        return f"[{x},{y}]"

    def _point_at(self, x: int, y: int) -> str:
        """Record the pointer position and return it as a target string."""
        self._last_pointer = (x, y)
        return self._point(x, y)

    def _focus_target(self) -> str:
        """Target for coordinate-free keyboard/typing actions.

        The Session MCP Server can't resolve ':focus', so fall back to the last
        pointer position (the element the model just interacted with), or 'body'
        if nothing has been clicked yet.
        """
        if self._last_pointer is not None:
            return self._point(*self._last_pointer)
        return "body"

    def click_at(self, x: int, y: int) -> EnvState:
        self._tool("act_click", target=self._point_at(x, y))
        return self.current_state()

    def double_click_at(self, x: int, y: int) -> EnvState:
        # The Session MCP Server has no native double-click; emulate it.
        self._tool("act_click", target=self._point_at(x, y))
        self._tool("act_click", target=self._point_at(x, y))
        return self.current_state()

    def triple_click_at(self, x: int, y: int) -> EnvState:
        for _ in range(3):
            self._tool("act_click", target=self._point_at(x, y))
        return self.current_state()

    def middle_click_at(self, x: int, y: int) -> EnvState:
        self._tool("act_click", target=self._point_at(x, y), options={"button": "middle"})
        return self.current_state()

    def right_click_at(self, x: int, y: int) -> EnvState:
        self._tool("act_click", target=self._point_at(x, y), options={"button": "right"})
        return self.current_state()

    def hover_at(self, x: int, y: int) -> EnvState:
        self._tool("act_mouseMove", target=self._point_at(x, y))
        return self.current_state()

    def mouse_down(self, x: int, y: int) -> EnvState:
        # No low-level button hold is exposed over MCP; move the pointer so the
        # position is at least correct, but a held press cannot be produced.
        self._warn_once(
            "mouse_down",
            "mouse_down/mouse_up (press-and-hold) is not supported by the "
            "Session MCP Server; only the pointer move is performed.",
        )
        self._tool("act_mouseMove", target=self._point_at(x, y), options={"persistent": True})
        return self.current_state()

    def mouse_up(self, x: int, y: int) -> EnvState:
        self._tool("act_mouseMove", target=self._point_at(x, y))
        return self.current_state()

    def drag_and_drop(
        self, x: int, y: int, destination_x: int, destination_y: int
    ) -> EnvState:
        # Drag needs a sustained button press between two points, which the
        # Session MCP Server cannot express. Move the pointer along the path as
        # a best effort so hover-driven UIs still react.
        self._warn_once(
            "drag_and_drop",
            "drag_and_drop is not supported by the Session MCP Server; "
            "performing pointer moves only (no button hold).",
        )
        self._tool("act_mouseMove", target=self._point_at(x, y), options={"persistent": True})
        self._tool("act_mouseMove", target=self._point_at(destination_x, destination_y))
        return self.current_state()

    # -- Scrolling -----------------------------------------------------------

    def scroll_at(
        self,
        x: int,
        y: int,
        direction: Literal["up", "down", "left", "right"],
        magnitude: int = 800,
    ) -> EnvState:
        axis, amount = self._scroll_axis_amount(direction, magnitude)
        self._tool(
            "act_scroll",
            target=self._point_at(x, y),
            amount=amount,
            options={"direction": axis},
        )
        return self.current_state()

    def scroll_document(
        self, direction: Literal["up", "down", "left", "right"]
    ) -> EnvState:
        width, height = self.screen_size()
        # Scroll by ~90% of the viewport, matching a PageUp/PageDown feel.
        magnitude = int((height if direction in ("up", "down") else width) * 0.9)
        axis, amount = self._scroll_axis_amount(direction, magnitude)
        # 'html' is the reliable full-page scroll target per the docs.
        self._tool("act_scroll", target="html", amount=amount, options={"direction": axis})
        return self.current_state()

    @staticmethod
    def _scroll_axis_amount(direction: str, magnitude: int) -> tuple[str, int]:
        if direction == "up":
            return "vertical", -magnitude
        if direction == "down":
            return "vertical", magnitude
        if direction == "left":
            return "horizontal", -magnitude
        if direction == "right":
            return "horizontal", magnitude
        raise ValueError(f"Unsupported direction: {direction}")

    # -- Typing --------------------------------------------------------------

    def type_text(self, text: str, press_enter: bool = False) -> EnvState:
        # No coordinate is given, so type into the last interacted-with element
        # (the model clicks a field before typing). Append at the cursor.
        target = self._focus_target()
        self._tool(
            "act_type",
            target=target,
            text=text,
            options={"overwrite": False, "followFocus": True},
        )
        if press_enter:
            self._tool("act_keyPress", target=target, key="Enter")
        return self.current_state()

    def type_text_at(
        self,
        x: int,
        y: int,
        text: str,
        press_enter: bool = False,
        clear_before_typing: bool = True,
    ) -> EnvState:
        target = self._point_at(x, y)
        self._tool(
            "act_type",
            target=target,
            text=text,
            options={"overwrite": clear_before_typing, "followFocus": True},
        )
        if press_enter:
            self._tool("act_keyPress", target=target, key="Enter")
        return self.current_state()

    # -- Keyboard ------------------------------------------------------------

    def key_combination(self, keys: list[str]) -> EnvState:
        options: dict = {}
        main_key = None
        for key in keys:
            modifier = _MODIFIERS.get(key.lower())
            if modifier:
                options[modifier] = True
            else:
                main_key = key
        if main_key is None:
            # Pure modifier combo (e.g. holding Shift) has no press to send.
            self._warn_once(
                "modifier_only",
                f"Ignoring modifier-only key combination: {keys}",
            )
            return self.current_state()
        self._tool(
            "act_keyPress",
            target=self._focus_target(),
            key=self._map_key(main_key),
            options=options,
        )
        return self.current_state()

    def press_key(self, key: str) -> EnvState:
        return self.key_combination([key])

    def key_down(self, key: str) -> EnvState:
        # No press-and-hold primitive exists; a lone key_down cannot be honored.
        self._warn_once(
            "key_down",
            "key_down/key_up (press-and-hold) is not supported; the key is "
            "pressed once on key_up instead.",
        )
        return self.current_state()

    def key_up(self, key: str) -> EnvState:
        self._tool("act_keyPress", target=self._focus_target(), key=self._map_key(key))
        return self.current_state()

    @staticmethod
    def _map_key(key: str) -> str:
        if len(key) == 1:
            return key  # Printable character; preserve case.
        return _KEY_MAP.get(key.lower(), key)

    # -- Waiting -------------------------------------------------------------

    def wait(self, seconds: int = 1) -> EnvState:
        time.sleep(seconds)
        return self.current_state()

    def wait_5_seconds(self) -> EnvState:
        time.sleep(5)
        return self.current_state()

    def take_screenshot(self) -> EnvState:
        return self.current_state()

    # -- Extra tools beyond the vision-based built-ins ------------------------

    def tool_guidance(self) -> str:
        """Keep perception visual first; DOM snapshots are the fallback.

        The policy applies to *reading* the page, not to acting on it. Left to
        its own judgement the model drifts towards reading the DOM every turn,
        which makes for a worse agent: it stops looking at the screenshot and so
        stops noticing state that only exists visually (an overlay covering the
        control, a spinner, a rendered chart, an element that moved).

        Acting is the opposite case. Once a reliable target is known, a wf-id or
        selector cannot miss where a coordinate can, so there is no reason to
        discourage it -- and for a native <select> it is the only thing that
        works at all.
        """
        return (
            "You are operating a real browser page through screenshots.\n"
            "\n"
            "READING THE PAGE. Work from the screenshot by default: it is the "
            "ground truth for what a user can actually see. Use inspect_dom or "
            "inspect_accessibility_tree only when the screenshot cannot answer "
            "the question:\n"
            "- the text you need is too small, clipped or ambiguous to read "
            "reliably from the image;\n"
            "- several controls look alike and you cannot tell which is which;\n"
            "- an action errored, or you repeated it and the screenshot did not "
            "change the way you expected, and you need to find out why;\n"
            "- you need an exact attribute or value, such as the value of an "
            "<option>.\n"
            "After one such lookup, go back to reading the screenshot. Do not "
            "start snapshotting the DOM every turn.\n"
            "\n"
            "ACTING ON THE PAGE. Clicking and typing on coordinates is the "
            "normal way to act. But when you already hold a wf-id from a "
            "snapshot, or a reliable CSS selector, prefer click_element and "
            "type_into_element: a coordinate can miss its target, an element "
            "reference cannot. This is especially true after a coordinate "
            "action failed with 'Target must resolve to editable element', "
            "which means it hit a wrapper instead of the input.\n"
            "\n"
            "A native <select> dropdown is a special case, not a fallback: its "
            "options are drawn by the operating system and never appear in a "
            "screenshot, so clicking it open cannot work. Always use "
            "select_option, passing the option's value attribute."
        )

    def extra_functions(self) -> list:
        """Expose the Session MCP Server's non-vision tools to the model.

        The predefined computer-use functions only offer "look at pixels, click
        a coordinate". Webfuse also exposes the DOM, the accessibility tree, and
        element-targeted actuation via wf-ids, which are strictly more reliable
        than coordinates and are the only way to drive some controls (a native
        <select> cannot be operated by clicking).

        Defined as closures rather than bound methods so that the generated
        declarations carry exactly these parameters, with no leading self.
        """

        def inspect_dom(
            interactive_only: bool = True, root: str = "body", max_tokens: int = 4000
        ) -> dict:
            """Fallback for reading: the DOM as text, with a wf-id per element.

            Read the screenshot first. Use this only when the screenshot cannot
            answer the question: text too small or clipped to read reliably,
            controls that look alike, an action that errored or did nothing, or
            an exact attribute you need such as an <option> value. Then pass a
            returned wf-id to click_element, type_into_element or select_option
            to act on that exact element instead of guessing a pixel.

            Args:
              interactive_only: Return only buttons, inputs, links and similar
                controls. Keep true when hunting for something to act on; set
                false when you need surrounding text or structure.
              root: CSS selector to scope the snapshot to one subtree. Narrow
                this when the area of interest is known, to cut noise.
              max_tokens: Upper bound on the size of the returned snapshot.
                Quality is reduced adaptively to fit.
            """
            result = self._tool(
                "see_domSnapshot",
                options={
                    "webfuseIDs": True,
                    "interactiveOnly": interactive_only,
                    "root": root,
                    "quality": 1,
                    "maxTokens": max_tokens,
                },
            )
            return {"dom": self._text(result)}

        def inspect_accessibility_tree(root: str = "body") -> dict:
            """Fallback for reading: accessibility tree (roles, names, ARIA).

            Same rule as inspect_dom -- read the screenshot first. Prefer this
            over inspect_dom when semantics matter more than markup, for example
            confirming whether a control really is checked, expanded, selected
            or disabled when the image is ambiguous, or finding an element by
            its accessible name. Nodes carry wf-ids usable as a target.

            Args:
              root: CSS selector to scope the tree to one subtree.
            """
            result = self._tool(
                "see_accessibilityTree",
                options={"webfuseIDs": True, "root": root, "quality": 1},
            )
            return {"accessibility_tree": self._text(result)}

        def click_element(target: str) -> dict:
            """Click an element by wf-id or CSS selector rather than by pixels.

            Prefer this over a coordinate click whenever you already hold a
            wf-id from a snapshot or a reliable CSS selector: a coordinate can
            miss its target, an element reference cannot. It is also the
            recovery step after a coordinate click missed or did nothing.

            Args:
              target: A wf-id from a snapshot, or a CSS selector.
            """
            self._tool("act_click", target=target, options={"waitForTarget": True})
            state = self.current_state()
            return {"url": state.url, "screenshot": state.screenshot}

        def type_into_element(
            target: str, text: str, overwrite: bool = True, press_enter: bool = False
        ) -> dict:
            """Type into an element by wf-id or CSS selector rather than pixels.

            Prefer this over a coordinate-based type whenever you already hold a
            wf-id or a reliable CSS selector. It is the required route after the
            error "Target must resolve to editable element", which means the
            coordinate landed on a wrapper rather than the input: take a DOM
            snapshot and target the inner input's wf-id directly.

            Args:
              target: A wf-id from a snapshot, or a CSS selector.
              text: The text to type.
              overwrite: Replace existing content. Set false to append.
              press_enter: Press Enter afterwards, e.g. to submit a form.
            """
            self._tool(
                "act_type",
                target=target,
                text=text,
                options={
                    "overwrite": overwrite,
                    "followFocus": True,
                    "waitForTarget": True,
                },
            )
            if press_enter:
                self._tool("act_keyPress", target=target, key="Enter")
            state = self.current_state()
            return {"url": state.url, "screenshot": state.screenshot}

        def select_option(target: str, value: str) -> dict:
            """Choose an option in a native <select> dropdown.

            Native dropdowns render as an OS-level popup that does not appear in
            screenshots, so clicking one open and clicking an option does not
            work. This is the only reliable way to set one. Read the option's
            value attribute (not its visible label) from inspect_dom first.

            Args:
              target: The <select> element, as a wf-id or CSS selector.
              value: The value attribute of the option to choose.
            """
            self._tool(
                "act_select",
                target=target,
                value=value,
                options={"waitForTarget": True},
            )
            state = self.current_state()
            return {"url": state.url, "screenshot": state.screenshot}

        def select_text(target: str, text: str, occurrence: int = 1) -> dict:
            """Highlight a run of text inside an element.

            Use before copying or replacing text, or to point at a specific
            phrase. Pass an empty text to clear the current selection.

            Args:
              target: The container to search, as a wf-id or CSS selector.
              text: The exact text to highlight.
              occurrence: Which match to select when the text repeats, 1-based.
            """
            self._tool(
                "act_textSelect",
                target=target,
                text=text,
                options={"occurrence": occurrence, "waitForTarget": True},
            )
            state = self.current_state()
            return {"url": state.url, "screenshot": state.screenshot}

        def read_selected_text() -> dict:
            """Read the text currently selected on the page.

            Use to confirm what select_text actually highlighted, or to capture
            a selection that was already present.
            """
            return {"selected_text": self._text(self._tool("see_textSelection"))}

        return [
            inspect_dom,
            inspect_accessibility_tree,
            click_element,
            type_into_element,
            select_option,
            select_text,
            read_selected_text,
        ]
