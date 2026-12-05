import asyncio
from pathlib import Path
import http.server
import tempfile
import threading
import sys
import unittest
import urllib.request

from unittest.mock import AsyncMock, Mock, patch

from backend.net import HttpClient, ImageCache, ImageServer, NetStats, Reply, allowed_image_url, downsized

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64


class Handler(http.server.BaseHTTPRequestHandler):
    hits = 0
    def log_message(self, *args): pass
    def do_GET(self):
        Handler.hits += 1
        if self.headers.get("If-None-Match") == '"v1"':
            self.send_response(304); self.end_headers(); return
        self.send_response(200); self.send_header("ETag", '"v1"'); self.send_header("Content-Length", "5"); self.end_headers()
        self.wfile.write(b"hello")


class StubClient:
    def __init__(self, replies):
        self.replies = replies; self.calls = []
    async def get_image(self, url):
        self.calls.append(url)
        return self.replies.get(url) or Reply(404, {}, b"")


class HelperTests(unittest.TestCase):
    def test_allowed_hosts(self):
        self.assertTrue(allowed_image_url("https://i.ytimg.com/vi/abc/hqdefault.jpg"))
        self.assertTrue(allowed_image_url("https://yt3.ggpht.com/x=s88"))
        self.assertFalse(allowed_image_url("http://i.ytimg.com/vi/a/b.jpg"))
        self.assertFalse(allowed_image_url("https://evil.example/ytimg.com"))
        self.assertFalse(allowed_image_url("https://i.ytimg.com.evil.example/a.jpg"))

    def test_downsized_only_small_video_thumbnails(self):
        url = "https://i.ytimg.com/vi/abc123/maxresdefault.jpg?sqp=x"
        self.assertEqual(downsized(url, 300), "https://i.ytimg.com/vi/abc123/mqdefault.jpg")
        self.assertEqual(downsized(url, 600), url)
        webp = "https://i.ytimg.com/vi_webp/abc123/hqdefault.webp"
        self.assertEqual(downsized(webp, 200), "https://i.ytimg.com/vi_webp/abc123/mqdefault.webp")
        self.assertEqual(downsized("https://yt3.ggpht.com/a=s88", 50), "https://yt3.ggpht.com/a=s88")

    def test_net_stats_slow_detection(self):
        stats = NetStats()
        stats.record(1.0); stats.record(2.0)
        self.assertFalse(stats.slow)
        stats.record(9.0); stats.record(12.0)
        self.assertTrue(stats.slow)
        fails = NetStats()
        fails.record(1, False); fails.record(1, False)
        self.assertTrue(fails.slow)


class ClientTests(unittest.TestCase):
    def test_revalidation_reuses_body_on_304(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            client = HttpClient()
            url = f"http://127.0.0.1:{server.server_address[1]}/feed"
            first = client.get_revalidated(url)
            second = client.get_revalidated(url)
            self.assertEqual((first.body, second.body, second.status), (b"hello", b"hello", 200))
            self.assertEqual(Handler.hits, 2)
        finally:
            server.shutdown()
            server.server_close()


class ImageTests(unittest.IsolatedAsyncioTestCase):
    async def test_image_redirects_follow_only_allowed_hosts(self):
        client = HttpClient()
        initial = "https://i.ytimg.com/one"
        other = "https://yt3.ggpht.com/image"
        ok = Reply(200, {"location": ""}, JPEG)
        def redirect(url): return Reply(302, {"location": url}, b"")
        with patch.object(client, "_image_request", side_effect=[redirect("/two"), redirect(other), ok]) as send:
            self.assertEqual((await client.get_image(initial)).body, JPEG)
            self.assertEqual([call.args[0] for call in send.await_args_list],
                             [initial, "https://i.ytimg.com/two", other])
        for location in ("https://example.org/image", "http://i.ytimg.com/image"):
            with self.subTest(location=location), patch.object(client, "_image_request", return_value=redirect(location)) as send:
                with self.assertRaises(ValueError):
                    await client.get_image(initial)
                send.assert_awaited_once()
        with patch.object(client, "_image_request", return_value=redirect(initial)) as send:
            with self.assertRaises(ValueError):
                await client.get_image(initial)
            self.assertEqual(send.await_count, 6)

    async def test_cache_dedupes_downloads_and_falls_back_to_original(self):
        with tempfile.TemporaryDirectory() as temp:
            original = "https://i.ytimg.com/vi/abc123/maxresdefault.jpg"
            client = StubClient({original: Reply(200, {"content-type": "image/jpeg"}, JPEG)})
            cache = ImageCache(Path(temp), client)
            first, second = await asyncio.gather(cache.get(original, 300), cache.get(original, 300))
            self.assertEqual(first[0], second[0])
            self.assertEqual(first[1], "image/jpeg")
            self.assertEqual(client.calls, ["https://i.ytimg.com/vi/abc123/mqdefault.jpg", original])
            await cache.get(original, 300)
            self.assertEqual(len(client.calls), 2)

    async def test_timed_out_cache_waiters_leave_no_download_backlog(self):
        with tempfile.TemporaryDirectory() as temp:
            cache = ImageCache(Path(temp), StubClient({}), concurrency=1)
            started = asyncio.Event()
            finish = asyncio.Event()
            downloads = []

            async def download(target, original, path):
                downloads.append(target)
                started.set()
                await finish.wait()
                path.write_bytes(JPEG)
                return path, "image/jpeg"

            first = "https://i.ytimg.com/first"
            abandoned = "https://i.ytimg.com/abandoned"
            next_url = "https://i.ytimg.com/next"
            with patch.object(cache, "_download", side_effect=download):
                owner = asyncio.create_task(cache.get(first))
                await asyncio.wait_for(started.wait(), 1)
                shared = asyncio.create_task(cache.get(first))
                await asyncio.sleep(0)
                owner.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await owner
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(cache.get(abandoned), 0.02)
                self.assertEqual(list(cache._inflight), [first])
                following = asyncio.create_task(cache.get(next_url))
                await asyncio.sleep(0)
                finish.set()
                await asyncio.wait_for(asyncio.gather(shared, following), 1)
                self.assertEqual(downloads, [first, next_url])
                self.assertFalse(cache._inflight)

    async def test_transfer_deadline_and_last_waiter_reap_transport(self):
        # A stand-in child blocks without contacting the network. The cache uses
        # its production subprocess cancellation path and a single download slot.
        spawn = asyncio.create_subprocess_exec
        for cancel_waiter in (False, True):
            with self.subTest(cancel_waiter=cancel_waiter), tempfile.TemporaryDirectory() as temp:
                client = HttpClient()
                cache = ImageCache(Path(temp), client, concurrency=1)
                children = []
                started = asyncio.Event()
                async def blocked(*args, **kwargs):
                    child = await spawn(sys.executable, "-c", "import time; time.sleep(60)", **kwargs)
                    children.append(child)
                    started.set()
                    return child

                with patch("backend.net.asyncio.create_subprocess_exec", side_effect=blocked), \
                     patch("backend.net.IMAGE_TRANSFER_TIMEOUT", 1 if not cancel_waiter else 30):
                    request = asyncio.create_task(cache.get("https://i.ytimg.com/one"))
                    await asyncio.wait_for(started.wait(), 3)
                    if cancel_waiter:
                        request.cancel()
                    done, _ = await asyncio.wait([request], timeout=5)
                    self.assertIn(request, done)
                    with self.assertRaises(asyncio.CancelledError if cancel_waiter else TimeoutError):
                        await request
                async def next_image(url):
                    self.assertIsNotNone(children[0].returncode)
                    return Reply(200, {"content-type": "image/jpeg"}, JPEG)
                with patch.object(client, "get_image", side_effect=next_image):
                    await asyncio.wait_for(cache.get("https://i.ytimg.com/two"), 2)
                self.assertFalse(cache._inflight)

    async def test_rejects_foreign_hosts_and_evicts_oldest(self):
        with tempfile.TemporaryDirectory() as temp:
            cache = ImageCache(Path(temp), StubClient({}), max_bytes=100)
            with self.assertRaises(ValueError): await cache.get("https://example.com/a.jpg")
            for index, age in enumerate((100, 200, 300)):
                path = Path(temp) / f"f{index}"; path.write_bytes(b"x" * 60)
                import os; os.utime(path, (age, age))
            cache.evict()
            self.assertEqual(sorted(entry.name for entry in Path(temp).iterdir()), ["f2"])

    async def test_header_deadline_covers_request_line_and_all_headers(self):
        server = ImageServer(Mock())
        reader = asyncio.StreamReader()
        writer = Mock()
        writer.wait_closed = AsyncMock()
        deadline = asyncio.timeout(None)
        reader.feed_data(b"GET /img HTTP/1.1\r\n")
        with patch("backend.net.asyncio.timeout", return_value=deadline) as timeout:
            task = asyncio.create_task(server._handle(reader, writer))
            await asyncio.sleep(0)
            reader.feed_data(b"Host: localhost\r\n")
            await asyncio.sleep(0)
            deadline.reschedule(asyncio.get_running_loop().time())
            await asyncio.wait_for(task, 1)
        timeout.assert_called_once_with(5)
        writer.transport.abort.assert_called_once()
        server.cache.get.assert_not_called()

    async def test_busy_server_rejects_then_accepts_after_disconnect(self):
        server = ImageServer(Mock())
        reader = asyncio.StreamReader()
        writer = Mock()
        writer.wait_closed = AsyncMock()
        with patch("backend.net.IMAGE_CONNECTION_LIMIT", 1):
            task = asyncio.create_task(server._handle(reader, writer))
            await asyncio.sleep(0)
            rejected = Mock()
            await server._handle(asyncio.StreamReader(), rejected)
            rejected.transport.abort.assert_called_once()
            reader.feed_eof()
            await task
            next_reader = asyncio.StreamReader()
            next_reader.feed_data(b"GET / HTTP/1.1\r\n\r\n")
            writer.drain = AsyncMock()
            await server._handle(next_reader, writer)
            self.assertIn(b"404 Not Found", writer.write.call_args.args[0])

    async def test_server_serves_cached_image_over_http(self):
        with tempfile.TemporaryDirectory() as temp:
            url = "https://i.ytimg.com/vi/abc123/hqdefault.jpg"
            cache = ImageCache(Path(temp), StubClient({url: Reply(200, {"content-type": "image/jpeg"}, JPEG)}))
            server = ImageServer(cache, 0)
            port = await server.start()
            try:
                def fetch(target):
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/img?u={target}", timeout=5) as response:
                            return response.status, response.read()
                    except urllib.error.HTTPError as error:
                        with error:
                            return error.code, b""
                self.assertEqual(await asyncio.to_thread(fetch, url), (200, JPEG))
                self.assertEqual((await asyncio.to_thread(fetch, "https://example.com/a.jpg"))[0], 403)
            finally:
                await server.stop()


if __name__ == "__main__":
    unittest.main()
