"""Browser discovery, isolated profile launch and CDP target selection."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx

from autoboss.config import CDPSettings

from .client import CDPConnectionError


def ensure_no_proxy_for_localhost(extra_hosts: tuple[str, ...] = ()) -> None:
    keys = ("NO_PROXY", "no_proxy")
    entries = [s.strip() for key in keys for s in os.getenv(key, "").split(",") if s.strip()]
    value = ",".join(dict.fromkeys([*entries, "127.0.0.1", "localhost", "::1", *extra_hosts]))
    for key in keys:
        os.environ[key] = value


def find_browser_executable(configured_path: str | None = None) -> Path | None:
    if configured_path:
        path = Path(os.path.expandvars(configured_path)).expanduser()
        return path if path.is_file() else None

    candidates = []
    if sys.platform == "win32":
        for root in (
            os.getenv("ProgramFiles", r"C:\Program Files"),
            os.getenv("ProgramFiles(x86)", r"C:\Program Files (x86)"),
            os.getenv("LOCALAPPDATA"),
        ):
            if root:
                candidates.extend(
                    [
                        Path(root) / "Google/Chrome/Application/chrome.exe",
                        Path(root) / "Microsoft/Edge/Application/msedge.exe",
                    ]
                )
    elif sys.platform == "darwin":
        for root in (Path("/Applications"), Path.home() / "Applications"):
            for name in ("Google Chrome", "Microsoft Edge", "Chromium"):
                candidates.append(root / f"{name}.app/Contents/MacOS/{name}")
    for path in candidates:
        if path.is_file():
            return path
    for name in (
        "google-chrome",
        "google-chrome-stable",
        "microsoft-edge",
        "microsoft-edge-stable",
        "chromium",
        "chromium-browser",
        "chrome",
        "msedge",
    ):
        if found := shutil.which(name):
            return Path(found)
    return None


def build_launch_command(
    browser_path: Path, user_data_dir: Path, port: int, start_url: str
) -> list[str]:
    return [
        str(browser_path),
        f"--remote-debugging-port={port}",
        f"--user-data-dir={user_data_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        start_url,
    ]


def launch_browser(settings: CDPSettings, start_url: str | None = None) -> subprocess.Popen[Any]:
    ensure_no_proxy_for_localhost((settings.host,))
    browser = find_browser_executable(settings.chrome_path)
    if not browser:
        raise FileNotFoundError("Chrome/Edge not found. Configure cdp.chrome_path.")
    profile = Path(settings.resolved_user_data_dir()).expanduser().resolve()
    profile.mkdir(parents=True, exist_ok=True)
    return subprocess.Popen(
        build_launch_command(
            browser, profile, settings.port, start_url or settings.boss_recruiter_url
        ),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=(subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
        if sys.platform == "win32"
        else 0,
    )


async def check_cdp_endpoint(host: str, port: int, timeout_sec: float = 5.0) -> dict[str, Any]:
    ensure_no_proxy_for_localhost((host,))
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    base = f"http://{host}:{port}"
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=timeout_sec) as http:
            version = (await http.get(base + "/json/version")).raise_for_status().json()
            tabs = (await http.get(base + "/json/list")).raise_for_status().json()
            if (
                not isinstance(version, dict)
                or not isinstance(tabs, list)
                or not all(isinstance(tab, dict) for tab in tabs)
            ):
                raise ValueError("Invalid CDP version or tab list")
            return {"version": version, "tabs": tabs}
    except (httpx.HTTPError, ValueError) as exc:
        raise CDPConnectionError(f"CDP discovery failed at {base}: {exc}") from exc


async def select_target_ws_url(
    host: str, port: int, preferred_url_substring: str = "zhipin.com", timeout_sec: float = 5.0
) -> tuple[str, dict[str, Any]]:
    info = await check_cdp_endpoint(host, port, timeout_sec)
    pages = [t for t in info["tabs"] if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    if not pages:
        raise CDPConnectionError(f"No debuggable page found at {host}:{port}")
    tab = next((t for t in pages if preferred_url_substring in t.get("url", "")), pages[0])
    return tab["webSocketDebuggerUrl"], tab
