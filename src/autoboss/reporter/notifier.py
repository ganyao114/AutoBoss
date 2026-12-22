"""Webhook notification helpers for Feishu, WeCom, and generic endpoints."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from autoboss.config import NotifierSettings

logger = logging.getLogger(__name__)


def build_webhook_payload(
    webhook_type: str,
    title: str,
    summary_lines: list[str],
) -> dict[str, Any]:
    """Build a webhook JSON payload formatted for Feishu, WeCom, or generic receivers."""
    kind = webhook_type.strip().lower()

    if kind == "feishu":
        content_rows = (
            [[{"tag": "text", "text": line}] for line in summary_lines]
            if summary_lines
            else [[{"tag": "text", "text": title}]]
        )
        return {
            "msg_type": "post",
            "content": {
                "post": {
                    "zh_cn": {
                        "title": title,
                        "content": content_rows,
                    }
                }
            },
        }

    if kind == "wecom":
        markdown_lines = [f"### {title}", *summary_lines] if summary_lines else [f"### {title}"]
        return {
            "msgtype": "markdown",
            "markdown": {
                "content": "\n".join(markdown_lines),
            },
        }

    text = "\n".join([title, *summary_lines]) if summary_lines else title
    return {
        "title": title,
        "lines": list(summary_lines),
        "text": text,
    }


async def send_webhook_notification(
    settings: NotifierSettings,
    title: str,
    summary_lines: list[str],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> bool:
    """Send an async JSON webhook notification.

    Returns ``False`` without making any network call if ``settings.webhook_url`` is empty.
    Never raises on HTTP or transport errors so notification failures cannot crash the pipeline.
    """
    url = settings.webhook_url.strip()
    if not url:
        return False

    payload = build_webhook_payload(settings.webhook_type, title, summary_lines)

    try:
        async with httpx.AsyncClient(timeout=15.0, transport=transport) as client:
            response = await client.post(url, json=payload)
        if 200 <= response.status_code < 300:
            return True
        logger.warning(
            "Webhook notification failed with HTTP %s: %s",
            response.status_code,
            response.text[:200],
        )
        return False
    except Exception as exc:
        logger.warning("Webhook notification failed due to error: %s", exc)
        return False
