"""Exercise long-lived Gateway streams, reconnect cursors and gaps without a broker."""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from watching import watch


class WatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_cursor_reconnect_gap_and_retained_replay(self):
        for gap in (410, 200):
            with self.subTest(gap=gap):
                await self.replay(gap)

    async def replay(self, gap):
        cursors = []
        headers = {"content-type": "text/event-stream"}

        def gateway(request):
            self.assertEqual(request.url.path, "/services/demo/events/task")
            self.assertEqual(request.headers["authorization"], "Bearer scoped")
            cursors.append(request.headers.get("last-event-id"))
            if len(cursors) == 2:
                return httpx.Response(gap, headers=headers, text="event: gap\ndata: {}\n\n")
            key, status = ("one", "running") if len(cursors) == 1 else ("two", "completed")
            data = json.dumps({"event_id": key, "task_id": "task", "status": status})
            return httpx.Response(
                200,
                headers=headers,
                text=(
                    ": heart beat\r\nevent: ready\r\ndata: {}\r\n\r\n"
                    f"id: {key}\r\nevent: status\r\ndata: {data}\r\n\r\n"
                ),
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(gateway), base_url="http://gateway"
        ) as client:
            coord = SimpleNamespace(
                client=client, authorization=lambda name: {"Authorization": "Bearer scoped"}
            )
            queue = asyncio.Queue()
            with patch("watching.RETRY_SECONDS", 0.001):
                await asyncio.wait_for(watch(coord, "demo", "task", queue), 1)
            self.assertEqual(cursors, [None, "one", None])
            self.assertEqual([queue.get_nowait()["event_id"] for _ in range(2)], ["one", "two"])

    async def test_idle_stream_stays_open_until_cancelled(self):
        closed = asyncio.Event()
        requests = []

        class Parked(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'event: status\ndata: {"task_id":"task","event_id":"one","status":"running"}\n\n'
                await asyncio.Event().wait()

            async def aclose(self):
                closed.set()

        def gateway(request):
            requests.append(request.url.path)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Parked())

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(gateway), base_url="http://gateway"
        ) as client:
            coord = SimpleNamespace(client=client, authorization=lambda name: {})
            queue = asyncio.Queue()
            watcher = asyncio.create_task(watch(coord, "demo", "task", queue))
            await asyncio.wait_for(queue.get(), 1)
            self.assertFalse(watcher.done())
            watcher.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await watcher
            self.assertTrue(closed.is_set())
            self.assertEqual(requests, ["/services/demo/events/task"])
