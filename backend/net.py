from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from .cache import ByteTTLCache

LOGGER = logging.getLogger(__name__)
WARM_URLS = (
    "https://www.youtube.com/", "https://i.ytimg.com/", "https://yt3.ggpht.com/",
    "https://sponsor.ajay.app/", "https://lrclib.net/",
)
IMAGE_HOST_SUFFIXES = ("ytimg.com", "ggpht.com", "googleusercontent.com")
DEFAULT_IMAGE_PORT = 47865
IMAGE_CONNECTION_LIMIT = 32
IMAGE_TRANSFER_TIMEOUT = 15
IMAGE_HEADER_TIMEOUT = 5
IMAGE_WRITE_TIMEOUT = 5
MAX_IMAGE_HEADER_BYTES = 16 * 1024
MAX_IMAGE = 4 * 1024 * 1024
VI_THUMB = re.compile(r"^(/vi(?:_webp)?/[A-Za-z0-9_-]+/)(?:maxresdefault|sddefault|hqdefault)(\.(?:jpg|webp))$")


@dataclass
class Reply:
    status: int
    headers: dict[str, str]
    body: bytes


class NetStats:
    """Rolling view of how healthy the connection to YouTube is."""

    def __init__(self, window: int = 6, slow_seconds: float = 6.0) -> None:
        self.samples: deque[tuple[float, bool]] = deque(maxlen=window)
        self.slow_seconds = slow_seconds

    def record(self, seconds: float, ok: bool = True) -> None:
        self.samples.append((seconds, ok))

    @property
    def slow(self) -> bool:
        if len(self.samples) < 2: return False
        recent = list(self.samples)[-3:]
        failures = sum(1 for _, ok in recent if not ok)
        durations = [seconds for seconds, ok in recent if ok]
        average = sum(durations) / len(durations) if durations else 0
        return failures >= 2 or (len(durations) >= 2 and average > self.slow_seconds)


class HttpClient:
    """One pooled, keep-alive session shared by every plain-HTTP call of the backend."""

    def __init__(self, proxy: str | None = None, user_agent: str = "OmaTube", pool_size: int = 16) -> None:
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers["User-Agent"] = user_agent
        retry = Retry(total=2, backoff_factor=0.25, status_forcelist=(502, 503, 504), allowed_methods=("GET", "HEAD"))
        adapter = HTTPAdapter(pool_connections=8, pool_maxsize=pool_size, max_retries=retry)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        if proxy: self.session.proxies = {"http": proxy, "https": proxy}
        self._validators = ByteTTLCache(16 * 1024 * 1024, 256, 7200)
        self._lock = threading.Lock()

    def get(self, url: str, timeout: float = 8.0, headers: dict[str, str] | None = None, max_bytes: int = 2 * 1024 * 1024) -> Reply:
        with self.session.get(url, headers=headers, timeout=(min(timeout, 5.0), timeout), stream=True) as response:
            return self._read_reply(response, max_bytes)

    @staticmethod
    def _read_reply(response: requests.Response, max_bytes: int) -> Reply:
        body = bytearray()
        for chunk in response.iter_content(64 * 1024):
            body.extend(chunk)
            if len(body) > max_bytes: raise ValueError("Ответ слишком велик")
        return Reply(response.status_code, {key.lower(): value for key, value in response.headers.items()}, bytes(body))

    async def get_image(self, url: str) -> Reply:
        for _ in range(6):  # Initial request plus at most five redirects.
            if not allowed_image_url(url):
                raise ValueError("Хост изображения не разрешён")
            reply = await self._image_request(url)
            if reply.status not in (301, 302, 303, 307, 308) or not reply.headers["location"]:
                return reply
            url = urljoin(url, reply.headers["location"])
        raise ValueError("Слишком много перенаправлений изображения")

    async def _image_request(self, url: str) -> Reply:
        # Keep proxy credentials out of argv and bypass user curl configuration.
        process = await asyncio.create_subprocess_exec(
            "/usr/bin/curl", "--disable", "--silent", "--globoff", "--proto", "=https",
            "--disallow-username-in-url", "--connect-timeout", "5", "--max-time", str(IMAGE_TRANSFER_TIMEOUT),
            "--max-filesize", str(MAX_IMAGE), "--user-agent", self.session.headers["User-Agent"],
            "--write-out", "%{stderr}%{json}", "--", url,
            env={"https_proxy": self.session.proxies.get("https", "")},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            body, metadata = await process.communicate()
        except asyncio.CancelledError:
            if process.returncode is None:
                try: process.kill()
                except ProcessLookupError: pass
            await process.communicate()  # Reap and drain before returning the download slot.
            raise
        if process.returncode:
            raise OSError(f"Thumbnail transfer failed (curl {process.returncode})")
        info = json.loads(metadata)
        return Reply(info["response_code"], {"content-type": info["content_type"] or "",
                                            "location": info["redirect_url"] or ""}, body)

    def get_revalidated(self, url: str, timeout: float = 8.0) -> Reply:
        """GET with ETag / Last-Modified: an unchanged feed costs a 304 instead of a full body."""
        with self._lock:
            known = self._validators.get(url)
        headers: dict[str, str] = {}
        if known:
            if known[0].get("etag"): headers["If-None-Match"] = known[0]["etag"]
            if known[0].get("last-modified"): headers["If-Modified-Since"] = known[0]["last-modified"]
        reply = self.get(url, timeout, headers)
        if reply.status == 304 and known: return Reply(200, known[0], known[1])
        if reply.status == 200 and (reply.headers.get("etag") or reply.headers.get("last-modified")):
            with self._lock:
                validators = {k: v for k, v in reply.headers.items() if k in {"etag", "last-modified"}}
                self._validators.put(url, (validators, reply.body), len(reply.body) + len(url.encode()) + 256)
        return reply

    def prune_cache(self) -> None:
        with self._lock:
            self._validators.prune()

    def json(self, url: str, timeout: float = 6.0, not_found: Any = None, headers: dict[str, str] | None = None) -> Any:
        reply = self.get(url, timeout, {"Accept": "application/json", **(headers or {})})
        if reply.status == 404: return not_found
        if reply.status >= 400: raise OSError(f"HTTP {reply.status}")
        return json.loads(reply.body)

    def warm(self) -> int:
        """Open TLS connections ahead of the first real request."""
        ready = 0
        for url in WARM_URLS:
            try:
                self.session.head(url, timeout=(4, 4), allow_redirects=False).close(); ready += 1
            except requests.RequestException:
                continue
        return ready


def allowed_image_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = parsed.netloc.lower()
    return parsed.scheme == "https" and re.fullmatch(r"[a-z0-9.-]+", host) is not None and any(
        host == suffix or host.endswith("." + suffix) for suffix in IMAGE_HOST_SUFFIXES)


def downsized(url: str, width: int) -> str:
    """Video thumbnails come as 480-1280px images; small cards only need mqdefault (320x180)."""
    if not width or width > 340: return url
    parsed = urlparse(url)
    match = VI_THUMB.match(parsed.path)
    if not match or (parsed.hostname or "") != "i.ytimg.com": return url
    return parsed._replace(path=f"{match.group(1)}mqdefault{match.group(2)}", query="").geturl()


@dataclass
class ImageDownload:
    task: asyncio.Task[tuple[Path, str]]
    waiters: int = 0


class ImageCache:
    def __init__(self, directory: Path, client: HttpClient, max_bytes: int = 256 * 1024 * 1024, concurrency: int = 8) -> None:
        self.directory = directory
        self.client = client
        self.max_bytes = max_bytes
        self._inflight: dict[str, ImageDownload] = {}
        self._limit = asyncio.Semaphore(concurrency)
        self._writes = 0
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _path(self, url: str) -> Path:
        return self.directory / hashlib.sha256(url.encode()).hexdigest()

    @staticmethod
    def _type(path: Path) -> str:
        head = path.read_bytes()[:12]
        if head.startswith(b"\x89PNG"): return "image/png"
        if head.startswith(b"RIFF") and head[8:12] == b"WEBP": return "image/webp"
        if head[:3] == b"GIF": return "image/gif"
        return "image/jpeg"

    async def get(self, url: str, width: int = 0) -> tuple[Path, str]:
        if not allowed_image_url(url): raise ValueError("Хост изображения не разрешён")
        target = downsized(url, width)
        path = self._path(target)
        if path.is_file() and path.stat().st_size:
            os.utime(path)
            return path, self._type(path)
        download = self._inflight.get(target)
        if download is None:
            # Waiting belongs to the HTTP request. A timed-out request leaves no queued task.
            await self._limit.acquire()
            worker_started = False
            try:
                download = self._inflight.get(target)
                if download is None:
                    if path.is_file() and path.stat().st_size:
                        return path, self._type(path)
                    task = asyncio.create_task(self._download(target, url, path))
                    download = ImageDownload(task)
                    self._inflight[target] = download
                    task.add_done_callback(lambda done: self._finished(target, done))
                    worker_started = True
            finally:
                if not worker_started:
                    self._limit.release()

        download.waiters += 1
        try:
            return await asyncio.shield(download.task)
        finally:
            download.waiters -= 1
            if not download.waiters and not download.task.done():
                del self._inflight[target]
                download.task.cancel()

    def _finished(self, target: str, task: asyncio.Task) -> None:
        current = self._inflight.get(target)
        if current is not None and current.task is task:
            del self._inflight[target]
        self._limit.release()
        if not task.cancelled():
            task.exception()

    async def _download(self, target: str, original: str, path: Path) -> tuple[Path, str]:
        async with asyncio.timeout(IMAGE_TRANSFER_TIMEOUT):
            reply = await self.client.get_image(target)
            if reply.status == 404 and target != original:
                reply = await self.client.get_image(original)
        if reply.status != 200 or not reply.body: raise OSError(f"HTTP {reply.status}")
        if not reply.headers.get("content-type", "").startswith("image/"): raise ValueError("Не изображение")
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(reply.body)
        os.replace(temporary, path)
        self._writes += 1
        if self._writes % 40 == 0: await asyncio.to_thread(self.evict)
        return path, self._type(path)

    def evict(self) -> None:
        files = []
        for entry in self.directory.iterdir():
            try: stat = entry.stat()
            except OSError: continue
            files.append((stat.st_mtime, stat.st_size, entry))
        total = sum(size for _, size, _ in files)
        if total <= self.max_bytes: return
        for _, size, entry in sorted(files):
            entry.unlink(missing_ok=True)
            total -= size
            if total <= self.max_bytes * 0.9: break


class ImageServer:
    """Loopback HTTP endpoint so QML Image items can load cached, proxied thumbnails."""

    def __init__(self, cache: ImageCache, port: int = DEFAULT_IMAGE_PORT) -> None:
        self.cache = cache
        self.port = port
        self._active_connections = 0
        self.server: asyncio.AbstractServer | None = None

    async def start(self) -> int:
        try:
            self.server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)
        except OSError:
            self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self.port

    async def stop(self) -> None:
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    @staticmethod
    async def _respond(writer: asyncio.StreamWriter, status: str, body: bytes = b"", content_type: str = "text/plain") -> None:
        writer.write((f"HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {len(body)}\r\n"
                      "Cache-Control: max-age=86400\r\nConnection: close\r\n\r\n").encode() + body)
        await asyncio.wait_for(writer.drain(), IMAGE_WRITE_TIMEOUT)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._active_connections >= IMAGE_CONNECTION_LIMIT:
            writer.transport.abort()
            return
        self._active_connections += 1
        try:
            async with asyncio.timeout(IMAGE_HEADER_TIMEOUT):
                line = await reader.readline()
                header_bytes = len(line)
                while header_bytes <= MAX_IMAGE_HEADER_BYTES:
                    header = await reader.readline()
                    if not header:
                        return
                    header_bytes += len(header)
                    if header in (b"\r\n", b"\n"):
                        break
                if header_bytes > MAX_IMAGE_HEADER_BYTES:
                    return
            parts = line.decode("latin-1").split()
            if len(parts) < 2 or parts[0] != "GET":
                return await self._respond(writer, "405 Method Not Allowed")
            parsed = urlparse(parts[1])
            query = parse_qs(parsed.query)
            if parsed.path != "/img" or "u" not in query:
                return await self._respond(writer, "404 Not Found")
            try: width = int(query.get("w", ["0"])[0])
            except ValueError: width = 0
            try:
                path, content_type = await asyncio.wait_for(self.cache.get(query["u"][0], width), 20)
            except (ValueError,):
                return await self._respond(writer, "403 Forbidden")
            except (OSError, TimeoutError, asyncio.TimeoutError):
                return await self._respond(writer, "502 Bad Gateway")
            await self._respond(writer, "200 OK", await asyncio.to_thread(path.read_bytes), content_type)
        except (ConnectionError, TimeoutError, ValueError):
            writer.transport.abort()
        finally:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), IMAGE_WRITE_TIMEOUT)
            except (ConnectionError, TimeoutError):
                writer.transport.abort()
            finally:
                self._active_connections -= 1
