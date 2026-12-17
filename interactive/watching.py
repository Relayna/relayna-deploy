"""Follow Gateway status events without a browser connection or a status poll loop."""

import asyncio
import json

import httpx
from fastapi import HTTPException

TERMINAL = {"completed", "failed", "cancelled", "canceled", "expired"}
RETRY_SECONDS = 0.5


async def frames(response):
    kind, data = "", []
    async for line in response.aiter_lines():
        if line.startswith("event:"):
            kind = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
        elif not line:
            if kind == "gap":
                raise HTTPException(410, "History cursor expired")
            if data and kind in {"", "status", "message"}:
                yield json.loads("\n".join(data))
            kind, data = "", []


async def watch(coord, service, task, queue):
    cursor, delay = None, RETRY_SECONDS
    while True:
        try:
            headers = {**coord.authorization(service), "Accept": "text/event-stream"}
            if cursor:
                headers["Last-Event-ID"] = cursor
            async with coord.client.stream(
                "GET",
                f"/services/{service}/events/{task}",
                headers=headers,
                timeout=httpx.Timeout(35, read=None),
            ) as response:
                if response.status_code == 410:
                    raise HTTPException(410, "History cursor expired")
                response.raise_for_status()
                if response.headers.get("content-type", "").split(";")[0] != "text/event-stream":
                    raise ValueError
                async for event in frames(response):
                    if not isinstance(event, dict) or event.get("task_id") != task:
                        raise ValueError
                    key = event.get("event_id")
                    if not isinstance(key, str) or not key.isascii() or not key.isprintable() or not key:
                        raise ValueError
                    if key != cursor:
                        await queue.put(event)
                        cursor, delay = key, RETRY_SECONDS
                        if event.get("status") in TERMINAL:
                            return
        except HTTPException as exc:
            if exc.status_code == 410:
                # A gap can be an SSE event inside a successful HTTP response.
                # Replay retained events, including any missed command response.
                cursor = None
        except (httpx.HTTPError, ValueError):
            pass
        await asyncio.sleep(delay)
        delay = min(delay * 2, 10)
