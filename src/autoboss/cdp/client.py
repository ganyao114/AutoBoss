"""Async CDP transport for a single page target."""

import asyncio
import base64
import inspect
import json
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import Any, Self

import websockets

Callback = Callable[[dict[str, Any]], Any]
logger = logging.getLogger(__name__)


class CDPError(RuntimeError):
    pass


class CDPConnectionError(CDPError):
    pass


class CDPCommandError(CDPError):
    pass


class CDPClient:
    def __init__(
        self,
        ws_url: str,
        *,
        connect_timeout_sec: float = 15,
        request_timeout_sec: float = 30,
        websocket_factory: Callable[[str], Awaitable[Any]] | None = None,
    ):
        self.ws_url = ws_url
        self.connect_timeout_sec = connect_timeout_sec
        self.request_timeout_sec = request_timeout_sec
        self._factory = websocket_factory
        self._ws = None
        self._reader: asyncio.Task | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._listeners: dict[str, list[Callback]] = defaultdict(list)
        self._tasks: set[asyncio.Future] = set()

    async def connect(self) -> Self:
        from .launcher import ensure_no_proxy_for_localhost

        if self._ws is not None:
            if self._reader and not self._reader.done():
                return self
            await self.close()
        ensure_no_proxy_for_localhost()
        try:
            async with asyncio.timeout(self.connect_timeout_sec):
                if self._factory is not None:
                    self._ws = await self._factory(self.ws_url)
                else:
                    options = {"max_size": None}
                    if "proxy" in inspect.signature(websockets.connect).parameters:
                        options["proxy"] = None
                    self._ws = await websockets.connect(self.ws_url, **options)
        except Exception as exc:
            raise CDPConnectionError(f"Failed to connect to CDP: {exc}") from exc
        self._reader = asyncio.create_task(self._read())
        return self

    async def __aenter__(self) -> Self:
        return await self.connect()

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    def _fail_pending(self, reason: str) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(CDPConnectionError(reason))

    async def close(self) -> None:
        ws, self._ws = self._ws, None
        tasks = self._tasks.copy()
        if self._reader:
            tasks.add(self._reader)
            self._reader = None
        tasks.discard(asyncio.current_task())
        for task in tasks:
            task.cancel()
        self._fail_pending("CDP connection closed")
        await asyncio.gather(*tasks, return_exceptions=True)
        if ws is not None:
            await ws.close()

    def on(self, event_method: str, callback: Callback) -> None:
        self._listeners[event_method].append(callback)

    def off(self, event_method: str, callback: Callback) -> None:
        callbacks = self._listeners.get(event_method, [])
        if callback in callbacks:
            callbacks.remove(callback)

    def _callback_done(self, task: asyncio.Future) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (error := task.exception()):
            logger.error("CDP listener failed", exc_info=error)

    def _dispatch(self, message: dict[str, Any]) -> None:
        if "id" in message:
            future = self._pending.get(message["id"])
            if future and not future.done():
                future.set_result(message)
            return
        for callback in tuple(self._listeners.get(message.get("method"), ())):
            try:
                result = callback(message.get("params", {}))
                # A handler may issue its own command, so never block the reader on it.
                if inspect.isawaitable(result):
                    task = asyncio.ensure_future(result)
                    self._tasks.add(task)
                    task.add_done_callback(self._callback_done)
            except Exception:
                logger.exception("CDP listener failed")

    async def _read(self) -> None:
        reason = "CDP connection closed"
        try:
            while True:
                message = json.loads(await self._ws.recv())
                self._dispatch(message)
        except Exception as exc:
            reason = f"CDP reader stopped: {exc}"
        finally:
            self._fail_pending(reason)

    async def send(
        self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None
    ) -> dict[str, Any]:
        if self._ws is None or not self._reader or self._reader.done():
            raise CDPConnectionError("CDP is disconnected")
        self._next_id += 1
        key = self._next_id
        payload = json.dumps({"id": key, "method": method, "params": params or {}})
        future = self._pending[key] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(self.request_timeout_sec if timeout is None else timeout):
                await self._ws.send(payload)
                response = await future
        except TimeoutError as exc:
            raise CDPCommandError(f"{method} timed out") from exc
        except CDPConnectionError:
            raise
        except Exception as exc:
            raise CDPConnectionError(f"{method} send failed: {exc}") from exc
        finally:
            self._pending.pop(key, None)
        if "error" in response:
            raise CDPCommandError(f"{method}: {response['error']}")
        return response.get("result", {})

    async def navigate(self, url: str) -> dict[str, Any]:
        return await self.send("Page.navigate", {"url": url})

    async def evaluate(self, expression: str, await_promise: bool = True) -> Any:
        result = await self.send(
            "Runtime.evaluate",
            {"expression": expression, "awaitPromise": await_promise, "returnByValue": True},
        )
        if "exceptionDetails" in result:
            raise CDPCommandError(f"JavaScript evaluation failed: {result['exceptionDetails']}")
        return result.get("result", {}).get("value")

    async def get_current_url(self) -> str:
        return await self.evaluate("window.location.href")

    async def scroll_by(self, delta_y: float, selector: str | None = None) -> None:
        target = f"document.querySelector({json.dumps(selector)})" if selector else "window"
        await self.evaluate(f"{target}?.scrollBy(0, {json.dumps(delta_y, allow_nan=False)})")

    async def capture_screenshot(self, clip: dict | None = None, format: str = "png") -> bytes:
        params: dict[str, Any] = {"format": format}
        if clip:
            params.update(clip={"scale": 1, **clip}, captureBeyondViewport=True)
        result = await self.send("Page.captureScreenshot", params)
        return base64.b64decode(result["data"])

    async def capture_element_screenshot(self, selector: str) -> bytes | None:
        rect = await self.evaluate(f"""(() => {{
            const el = document.querySelector({json.dumps(selector)});
            if (!el) return null;
            const r = el.getBoundingClientRect();
            return {{x:r.left+window.scrollX, y:r.top+window.scrollY,
                    width:r.width, height:r.height}};
        }})()""")
        if not rect or rect["width"] <= 0 or rect["height"] <= 0:
            return None
        return await self.capture_screenshot(rect)
