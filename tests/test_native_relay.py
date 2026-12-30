"""Native relay integration tests using only synthetic H.264 and local sockets."""

import asyncio
import base64
import ipaddress
import shutil
import socket
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.alarmdotcom.native_relay import NativeH264Relay, build_srtp_sdp


def test_sdp_rejects_injected_fields():
    """Upstream data cannot inject arbitrary SDP lines."""
    key = base64.b64encode(bytes(30)).decode()
    with pytest.raises(ipaddress.AddressValueError):
        build_srtp_sdp({"vp": 5004, "vck": key, "vip": "127.0.0.1\na=bad"})
    with pytest.raises(ValueError, match="Invalid SRTP port"):
        build_srtp_sdp({"vp": 65535, "vck": key})


@pytest.mark.enable_socket
@pytest.mark.asyncio
async def test_failed_ffmpeg_start_cleans_relay():
    """Failed executable startup must close the private listening socket."""
    relay = NativeH264Relay()
    with (
        patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=FileNotFoundError)),
        pytest.raises(FileNotFoundError),
    ):
        await relay._start(["-i", "synthetic"])
    assert relay.url is None
    assert relay._server is None
    assert not relay.running


@pytest.mark.enable_socket
@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
async def test_srtp_relay_delivers_decodable_frame():
    """Send real encrypted synthetic H.264 and decode a frame from the local feed."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    key = base64.b64encode(bytes(range(30))).decode()
    relay = NativeH264Relay()
    sender = receiver = None
    try:
        await relay.start_srtp({"vp": port, "vck": key})
        await asyncio.sleep(0.3)
        sender = await asyncio.create_subprocess_exec(
            "ffmpeg", "-v", "error", "-re", "-f", "lavfi",
            "-i", "color=c=blue:s=160x90:r=10", "-t", "8",
            "-c:v", "libx264", "-tune", "zerolatency", "-g", "10", "-pix_fmt", "yuv420p",
            "-an", "-f", "rtp", "-srtp_out_suite", "AES_CM_128_HMAC_SHA1_80",
            "-srtp_out_params", key, f"srtp://127.0.0.1:{port}",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        assert relay.url is not None
        receiver = await asyncio.create_subprocess_exec(
            "ffmpeg", "-v", "error", "-i", relay.url, "-frames:v", "1", "-f", "null", "-",
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(receiver.communicate(), 20)
        assert receiver.returncode == 0, err.decode(errors="replace")
    finally:
        for process in (sender, receiver):
            if process is not None and process.returncode is None:
                process.kill()
                await process.communicate()
        await relay.stop()
    assert relay.url is None
    assert relay._sdp_path is None
