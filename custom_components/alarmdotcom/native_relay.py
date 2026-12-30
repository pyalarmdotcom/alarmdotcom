"""Remux mobile native H.264 to a short-lived, private local MPEG-TS feed.

Based on Steve Reid's native relay contribution (PR #247). FFmpeg is a
publisher, not an RTSP server; serve its output through an owned loopback socket.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import os
import secrets
import socket
import tempfile
from typing import Any
from urllib.parse import urlsplit

_CRYPTO_SUITE = "AES_CM_128_HMAC_SHA1_80"


def build_srtp_sdp(endpoint: dict[str, Any]) -> str:
    """Validate native endpoint values before writing any SDP fields."""
    port = int(endpoint.get("vp") or 5004)
    if not 1024 <= port <= 65534:
        raise ValueError("Invalid SRTP port")
    key = endpoint.get("vck")
    if not isinstance(key, str) or len(base64.b64decode(key, validate=True)) != 30:
        raise ValueError("Invalid SRTP key")
    remote = endpoint.get("vip")
    # The remote address, if supplied, must be an actual IP literal.
    rtcp = f"a=rtcp:{port + 1}"
    if remote and remote != "-1":
        address = ipaddress.IPv4Address(remote)
        rtcp += f" IN IP4 {address}"
    return (
        "v=0\n"
        "o=- 0 0 IN IP4 0.0.0.0\n"
        "s=Alarm.com\n"
        "c=IN IP4 0.0.0.0\n"
        "t=0 0\n"
        f"m=video {port} RTP/SAVP 96\n"
        "a=rtpmap:96 H264/90000\n"
        f"{rtcp}\n"
        f"a=crypto:1 {_CRYPTO_SUITE} inline:{key}\n"
    )


class NativeH264Relay:
    """One reader, bounded lifetime and no credentials in process output."""

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._server: asyncio.AbstractServer | None = None
        self._expiry: asyncio.Task[None] | None = None
        self._reader: asyncio.Task[Any] | None = None
        self._lock = asyncio.Lock()
        self._sdp_path: str | None = None
        self._path = ""
        self._url: str | None = None

    @property
    def running(self) -> bool:
        """Return whether the feed still has a live publisher."""
        return self._proc is not None and self._proc.returncode is None and self._server is not None

    @property
    def url(self) -> str | None:
        """Return the unguessable loopback URL while the publisher is active."""
        return self._url if self.running else None

    async def _start(self, input_args: list[str]) -> None:
        self._path = "/" + secrets.token_urlsafe(24)
        self._server = await asyncio.start_server(
            self._serve, "127.0.0.1", 0, limit=4096
        )
        port = self._server.sockets[0].getsockname()[1]
        self._url = f"http://127.0.0.1:{port}{self._path}"
        try:
            self._proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                *input_args, "-an", "-c:v", "copy", "-f", "mpegts", "pipe:1",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            self._expiry = asyncio.create_task(self._expire())
        except BaseException:
            await self._stop_locked()
            raise

    async def _expire(self) -> None:
        try:
            # Stop if no consumer connects; cap the total native session lifetime.
            await asyncio.sleep(30)
            if self._reader is None:
                await self.stop()
                return
            await asyncio.sleep(870)
            await self.stop()
        except asyncio.CancelledError:
            raise

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        claimed = False
        try:
            headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            request = headers.split(b"\r\n", 1)[0].split()
            if (len(request) != 3 or request[0] != b"GET"
                    or request[1] != self._path.encode() or self._reader is not None
                    or not self.running):
                writer.write(b"HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            self._reader = task
            claimed = True
            proc = self._proc
            if proc is None or proc.stdout is None:
                return
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\nConnection: close\r\n\r\n")
            await writer.drain()
            while chunk := await asyncio.wait_for(proc.stdout.read(32768), timeout=30):
                writer.write(chunk)
                await asyncio.wait_for(writer.drain(), timeout=10)
        except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            if claimed and self._reader is task:
                await self.stop()

    async def stop(self) -> None:
        """Stop the reader, server, process and private temporary data."""
        async with self._lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        current = asyncio.current_task()
        tasks = [task for task in (self._expiry, self._reader) if task is not None and task is not current]
        self._expiry = self._reader = None
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        server, self._server = self._server, None
        self._url = None
        if server is not None:
            server.close()
            await server.wait_closed()
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            # Drain the pipe so asyncio's subprocess transport can finish.
            with contextlib.suppress(TimeoutError, ProcessLookupError):
                await asyncio.wait_for(proc.communicate(), timeout=5)
        path, self._sdp_path = self._sdp_path, None
        if path is not None:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(os.unlink, path)

    async def start_rtsp(self, url: str) -> None:
        """Remux an RTSP(S) source without exporting its upstream URL."""
        parts = urlsplit(url)
        if parts.scheme not in {"rtsp", "rtsps"} or not parts.hostname or any(c in url for c in "\r\n"):
            raise ValueError("Invalid native RTSP source")
        async with self._lock:
            await self._stop_locked()
            await self._start(["-rtsp_transport", "tcp", "-i", url])

    async def start_srtp(self, endpoint: dict[str, Any]) -> None:
        """Receive a mobile SRTP feed described by the validated SDP."""
        sdp = build_srtp_sdp(endpoint)

        def write_sdp() -> str:
            handle, path = tempfile.mkstemp(prefix="adc-srtp-", suffix=".sdp")
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                file.write(sdp)
            return path

        async with self._lock:
            await self._stop_locked()
            self._sdp_path = await asyncio.to_thread(write_sdp)
            try:
                await self._start(["-protocol_whitelist", "file,udp,rtp,crypto", "-i", self._sdp_path])
            except BaseException:
                await self._stop_locked()
                raise
        remote = endpoint.get("vip")
        if remote and remote != "-1":
            # Best-effort RTCP receiver report, as in the submitted relay.
            # No credentials are included in this datagram.
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                    sock.setblocking(False)
                    await asyncio.get_running_loop().sock_sendto(
                        sock, b"\x80\xc9\x00\x01\x00\x00\x00\x00",
                        (str(ipaddress.IPv4Address(remote)), int(endpoint.get("vp") or 5004) + 1),
                    )
            except OSError:
                pass
