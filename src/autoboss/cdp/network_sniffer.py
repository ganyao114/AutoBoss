"""Collect matching page responses and expose sticky signals for manual intervention."""

import asyncio
import base64
import json
import logging
import re
from collections.abc import Awaitable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from autoboss.models import utc_now

from .client import CDPClient, CDPError

logger = logging.getLogger(__name__)


@dataclass
class CapturedResponse:
    request_id: str
    url: str
    status: int
    mime_type: str
    body_text: str
    json_data: dict | list | None
    captured_at: datetime = field(default_factory=utc_now)


_STATIC_ASSET_EXT_RE = re.compile(
    r"\.(?:js|mjs|css|wasm|png|jpe?g|webp|gif|svg|woff2?|ttf|ico|map)$", re.I
)


def detect_risk_signal(
    url: str, status: int, json_data: dict | list | None = None, page_url: str = ""
) -> str | None:
    if status in (403, 429):
        return f"HTTP {status}"
    url_path = urlsplit(url).path if url else ""
    page_path = urlsplit(page_url).path if page_url else ""
    check_url = "" if _STATIC_ASSET_EXT_RE.search(url_path) else url_path
    if re.search(r"captcha|verify|security|/web/user/|/login\b", f"{check_url} {page_path}", re.I):
        return "Verification or login required"
    if isinstance(json_data, dict):
        code = str(json_data.get("code"))
        if code in {"37", "36", "17", "1001"}:
            return f"BOSS API code {code}"
    return None


def _matches(pattern: str, url: str) -> bool:
    if pattern in url:
        return True
    try:
        return re.search(pattern, url) is not None
    except re.error:
        return False


class CDPNetworkSniffer:
    def __init__(
        self, client: CDPClient, patterns: Iterable[str] | None = None, max_buffer_size: int = 200
    ):
        if max_buffer_size < 1:
            raise ValueError("max_buffer_size must be positive")
        self.max_buffer_size = max_buffer_size
        self.client = client
        self.patterns = (patterns,) if isinstance(patterns, str) else tuple(patterns or ())
        self.risk_signal: str | None = None
        self._pending: dict[str, tuple[str, int, str]] = {}
        self._buffer: list[CapturedResponse] = []
        self._changed = asyncio.Event()
        self._generation = 0
        self._active = False
        self._handlers = {
            "Network.responseReceived": self._received,
            "Network.loadingFinished": self._finished,
            "Network.loadingFailed": self._failed,
            "Network.requestWillBeSent": self._request,
        }

    async def start(self) -> None:
        if self._active:
            return
        self._active = True
        for method, callback in self._handlers.items():
            self.client.on(method, callback)
        try:
            await self.client.send("Network.enable")
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        self._buffer.clear()
        self._pending.clear()
        if not self._active:
            return
        self._active = False
        self._generation += 1
        for method, callback in self._handlers.items():
            self.client.off(method, callback)
        self._changed.set()

    def _request(self, params: dict[str, Any]) -> None:
        if params.get("type") == "Document":
            self.risk_signal = self.risk_signal or detect_risk_signal(
                params.get("request", {}).get("url", ""), 0, None, params.get("documentURL", "")
            )

    def _received(self, params: dict[str, Any]) -> None:
        if params.get("type") not in (None, "Document", "XHR", "Fetch"):
            return
        response = params["response"]
        url, status = response["url"], int(response["status"])
        self.risk_signal = self.risk_signal or detect_risk_signal(
            url, status, None, params.get("documentURL", "")
        )
        if not self.patterns or any(_matches(pattern, url) for pattern in self.patterns):
            self._pending[params["requestId"]] = (url, status, response.get("mimeType", ""))

    def _failed(self, params: dict[str, Any]) -> None:
        self._pending.pop(params["requestId"], None)

    def _finished(self, params: dict[str, Any]) -> Awaitable[None] | None:
        key = params["requestId"]
        if metadata := self._pending.pop(key, None):
            return self._capture(key, *metadata, self._generation)
        return None

    async def _capture(self, key: str, url: str, status: int, mime: str, generation: int) -> None:
        try:
            result = await self.client.send("Network.getResponseBody", {"requestId": key})
            body = result.get("body", "")
            if result.get("base64Encoded"):
                body = base64.b64decode(body, validate=True).decode("utf-8", errors="replace")
        except (CDPError, ValueError):
            logger.debug("Response body unavailable for request %s", key, exc_info=True)
            return
        if generation != self._generation:
            return
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if not isinstance(data, dict | list):
            data = None
        self.risk_signal = self.risk_signal or detect_risk_signal(url, status, data)
        if len(self._buffer) >= self.max_buffer_size:
            self._buffer.pop(0)
        self._buffer.append(CapturedResponse(key, url, status, mime, body, data))
        self._changed.set()

    def drain(self, pattern: str | None = None) -> list[CapturedResponse]:
        selected, remaining = [], []
        for item in self._buffer:
            if pattern is None or _matches(pattern, item.url):
                selected.append(item)
            else:
                remaining.append(item)
        self._buffer = remaining
        return selected

    async def wait_for_response(
        self, pattern: str, timeout: float = 10.0
    ) -> CapturedResponse | None:
        generation = self._generation
        try:
            async with asyncio.timeout(timeout):
                while generation == self._generation:
                    for index, item in enumerate(self._buffer):
                        if _matches(pattern, item.url):
                            return self._buffer.pop(index)
                    if not self._active:
                        return None
                    self._changed.clear()
                    await self._changed.wait()
        except TimeoutError:
            return None
        return None
