import asyncio
import base64
import json
import os
from unittest.mock import Mock

import httpx
import pytest

from autoboss.cdp import (
    CDPClient,
    CDPCommandError,
    CDPConnectionError,
    CDPNetworkSniffer,
    detect_risk_signal,
    ensure_no_proxy_for_localhost,
    launch_browser,
    launcher,
    select_target_ws_url,
)
from autoboss.config import CDPSettings


@pytest.fixture(autouse=True)
def proxy_env(monkeypatch):
    for key in ("no_proxy", "NO_PROXY"):
        monkeypatch.setenv(key, "example.org")


def test_launch(monkeypatch, tmp_path):
    ensure_no_proxy_for_localhost()
    ensure_no_proxy_for_localhost()
    for key in ("NO_PROXY", "no_proxy"):
        assert os.environ[key].split(",") == ["example.org", "127.0.0.1", "localhost", "::1"]
    browser = tmp_path / "chrome.exe"
    browser.touch()
    profile = tmp_path / "test profile"
    popen = Mock()
    monkeypatch.setattr(launcher.subprocess, "Popen", popen)
    settings = CDPSettings(
        host="chrome.local", chrome_path=str(browser), user_data_dir=str(profile)
    )
    assert launch_browser(settings) == popen.return_value
    assert profile.is_dir()
    assert "chrome.local" in os.environ["NO_PROXY"].split(",")
    popen.assert_called_once_with(
        [
            str(browser),
            "--remote-debugging-port=9222",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            settings.boss_recruiter_url,
        ],
        stdin=launcher.subprocess.DEVNULL,
        stdout=launcher.subprocess.DEVNULL,
        stderr=launcher.subprocess.DEVNULL,
        creationflags=(
            launcher.subprocess.DETACHED_PROCESS | launcher.subprocess.CREATE_NEW_PROCESS_GROUP
        )
        if launcher.sys.platform == "win32"
        else 0,
    )


async def test_discovery(monkeypatch):
    tabs = [
        {"type": "worker", "webSocketDebuggerUrl": "ws://worker"},
        {"type": "page", "url": "about:blank", "webSocketDebuggerUrl": "ws://first"},
        {"type": "page", "url": "https://zhipin.com", "webSocketDebuggerUrl": "ws://boss"},
    ]
    client = httpx.AsyncClient
    status = 200

    def handle(request):
        assert request.url.path in ("/json/version", "/json/list")
        return httpx.Response(status, json=tabs if request.url.path == "/json/list" else {})

    def factory(**kwargs):
        assert not kwargs["trust_env"]
        return client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(launcher.httpx, "AsyncClient", factory)
    assert await select_target_ws_url("localhost", 9222) == ("ws://boss", tabs[2])
    assert (await select_target_ws_url("localhost", 9222, "other"))[0] == "ws://first"
    tabs.clear()
    with pytest.raises(CDPConnectionError, match="page"):
        await select_target_ws_url("localhost", 9222)
    status = 500
    with pytest.raises(CDPConnectionError, match="9222"):
        await launcher.check_cdp_endpoint("localhost", 9222)


class Socket:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = asyncio.Queue()
        self.closed = False

    async def connect(self, url):
        assert url == "ws://test"
        return self

    async def send(self, message):
        self.sent.put_nowait(json.loads(message))

    async def recv(self):
        item = await self.incoming.get()
        if item is None:
            raise EOFError
        return json.dumps(item)

    async def close(self):
        self.closed = True

    def event(self, method, **params):
        self.incoming.put_nowait({"method": method, "params": params})

    async def next_command(self):
        return await asyncio.wait_for(self.sent.get(), 1)

    async def answer(self, method, result):
        msg = await self.next_command()
        assert msg["method"] == method
        self.incoming.put_nowait({"id": msg["id"], "result": result})
        return msg["params"]


@pytest.fixture
async def connected():
    socket = Socket()
    async with CDPClient(
        "ws://test", websocket_factory=socket.connect, request_timeout_sec=1
    ) as client:
        yield client, socket
    assert socket.closed


async def test_dispatch(connected):
    client, s = connected
    received = []
    client.on("test", received.append)
    a = asyncio.create_task(client.send("a"))
    b = asyncio.create_task(client.send("b"))
    first, second = await s.next_command(), await s.next_command()
    s.event("test", x=1)
    s.incoming.put_nowait({"id": second["id"], "error": {"message": "bad"}})
    s.incoming.put_nowait({"id": first["id"], "result": {"ok": 1}})
    assert await a == {"ok": 1}
    with pytest.raises(CDPCommandError, match="bad"):
        await b
    client.off("test", received.append)
    s.event("test", x=2)
    with pytest.raises(CDPCommandError, match="timed out"):
        await client.send("timeout", timeout=0.01)
    late = await s.next_command()
    s.incoming.put_nowait({"id": late["id"], "result": {}})
    task = asyncio.create_task(client.navigate("about:blank"))
    assert await s.answer("Page.navigate", {}) == {"url": "about:blank"}
    await task
    assert received == [{"x": 1}]


async def test_disconnect(connected):
    client, s = connected
    task = asyncio.create_task(client.send("pending"))
    await s.next_command()
    s.incoming.put_nowait(None)
    with pytest.raises(CDPConnectionError):
        await task
    with pytest.raises(CDPConnectionError):
        await client.send("after")


async def test_helpers(connected):
    client, s = connected
    task = asyncio.create_task(client.get_current_url())
    await s.answer("Runtime.evaluate", {"result": {"value": "about:blank"}})
    assert await task == "about:blank"
    task = asyncio.create_task(client.scroll_by(100, '[id="x"]'))
    params = await s.answer("Runtime.evaluate", {})
    assert json.dumps('[id="x"]') in params["expression"]
    await task
    task = asyncio.create_task(client.capture_element_screenshot("#missing"))
    await s.answer("Runtime.evaluate", {"result": {"value": None}})
    assert await task is None
    rect = {"x": 10, "y": 0, "width": 80, "height": 40}
    task = asyncio.create_task(client.capture_element_screenshot("canvas"))
    await s.answer("Runtime.evaluate", {"result": {"value": rect}})
    params = await s.answer("Page.captureScreenshot", {"data": "YWJj"})
    assert params["clip"] == rect | {"scale": 1}
    assert await task == b"abc"


async def test_capture(connected):
    client, s = connected
    sniffer = CDPNetworkSniffer(client, [r"/api/\d+", "detail"])
    start = asyncio.create_task(sniffer.start())
    await s.answer("Network.enable", {})
    await start

    def emit(key, url, status=200):
        s.event(
            "Network.responseReceived",
            requestId=key,
            response={"url": url, "status": status, "mimeType": "application/json"},
        )
        s.event("Network.loadingFinished", requestId=key)

    emit("ignore", "/static")
    emit("a", "/api/1")
    body = base64.b64encode('{"name":"张"}'.encode()).decode()
    params = await s.answer("Network.getResponseBody", {"body": body, "base64Encoded": True})
    assert params == {"requestId": "a"}
    emit("b", "/detail")
    await s.answer("Network.getResponseBody", {"body": "not json"})
    emit("c", "/api/2")
    await s.answer("Network.getResponseBody", {"body": '{"code":37}'})
    captured = await sniffer.wait_for_response("/api/2", timeout=1)
    assert captured.json_data == {"code": 37} and "37" in sniffer.risk_signal
    assert sniffer.drain("detail")[0].json_data is None
    assert sniffer.drain()[0].json_data == {"name": "张"}
    assert await sniffer.wait_for_response("missing", timeout=0.01) is None
    await sniffer.stop()


async def test_risk_outside_filter(connected):
    client, s = connected
    sniffer = CDPNetworkSniffer(client, ["detail"])
    task = asyncio.create_task(sniffer.start())
    await s.answer("Network.enable", {})
    await task
    s.event("Network.responseReceived", requestId="r", response={"url": "/other", "status": 429})
    await sniffer.wait_for_response("detail", timeout=0.01)
    assert "429" in sniffer.risk_signal
    await sniffer.stop()


@pytest.mark.parametrize("code", [37, 36, 17, "1001"])
def test_risk(code):
    assert detect_risk_signal("", 200, {"code": code}, "")
    assert detect_risk_signal("", 403, None, "")
    assert detect_risk_signal("", 200, None, "https://example.org/security/verify")
    assert detect_risk_signal("/captcha", 200)
    assert detect_risk_signal("/api", 200, {"code": 0}, "") is None
    assert (
        detect_risk_signal(
            "https://www.zhipin.com/wapi/zpjob/chat/geek/info?uid=123&securityId=abc",
            200,
            {"code": 0},
            "https://www.zhipin.com/web/chat/index",
        )
        is None
    )
    assert (
        detect_risk_signal(
            "https://www.zhipin.com/zhipin-security/web/boss/aegis_bg.wasm",
            200,
            None,
            "https://www.zhipin.com/web/chat/index",
        )
        is None
    )


async def test_default_transport(monkeypatch):
    async def connect(url, *, max_size, proxy):
        assert max_size is None and proxy is None
        return Socket()

    monkeypatch.setattr("autoboss.cdp.client.websockets.connect", connect)
    async with CDPClient("ws://test"):
        pass


async def test_filtered_buffer_and_stop():
    from unittest.mock import AsyncMock

    client = Mock()
    client.send = AsyncMock(return_value={"body": "{}"})
    sniffer = CDPNetworkSniffer(client, patterns=("geek/list",), max_buffer_size=2)
    await sniffer.start()

    def receive(key, kind, url):
        sniffer._received({"requestId": key, "type": kind, "response": {"url": url, "status": 200}})

    receive("asset", "Script", "/security/geek/list.js")
    receive("other", "XHR", "/unrelated")
    assert not sniffer.risk_signal and not sniffer._pending
    for key in "abc":
        receive(key, "Fetch", "/geek/list")
        await sniffer._finished({"requestId": key})
    assert [r.request_id for r in sniffer._buffer] == ["b", "c"]
    receive("next", "XHR", "/geek/list")
    receive("login", "Document", "/login")
    assert sniffer.risk_signal
    await sniffer.stop()
    assert not sniffer._pending and not sniffer.drain()
