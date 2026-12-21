"""Separate connection/read deadlines match the app without an aggregate cutoff."""
# isort: skip_file
import custom_components.alarmdotcom  # noqa: F401

import asyncio
import contextlib
import base64
import hashlib
import logging
import socket
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
import _pyalarmdotcomajax as library
from _pyalarmdotcomajax import AlarmBridge
from _pyalarmdotcomajax.websocket import client as ws_module
from aiohttp import web
from aiohttp.abc import AbstractResolver

from custom_components.alarmdotcom import hub as hub_module


class DelayedResolver(AbstractResolver):
    """Delay resolution without contacting an external resolver."""

    def __init__(self, delay):
        self.delay = delay

    async def resolve(self, host, port=0, family=socket.AF_INET):
        """Resolve the synthetic host to loopback."""
        await asyncio.sleep(self.delay)
        return [{"hostname": host, "host": "127.0.0.1", "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0}]

    async def close(self):
        """No external resolver resources are owned."""


@pytest.mark.enable_socket
@pytest.mark.parametrize("kind", ["base", "ha"])
@pytest.mark.parametrize("case", ["combined", "connect_stall", "read_stall", "cancel", "stream_idle"])
async def test_socket_phase_budgets_and_shared_session_lifecycle(hass, monkeypatch, kind, case):
    """Accept individually bounded phases and preserve the owning REST client."""
    budget = 0.3
    for module in [library, hub_module]:
        monkeypatch.setattr(module, "WS_CONNECT_TIMEOUT_S", budget)
        monkeypatch.setattr(module, "WS_UPGRADE_READ_TIMEOUT_S", budget)
    monkeypatch.setattr(ws_module, "WS_CONNECT_TIMEOUT_S", budget)
    monkeypatch.setattr(ws_module.WebSocketClient, "_retry_delay", staticmethod(lambda _attempts: 0))
    release = asyncio.Event()
    sent = asyncio.Event()
    observed = []

    async def upgrade(request):
        observed.append((request.headers.get("X-Synthetic"), request.cookies.get("session")))
        sent.set()
        if case in {"read_stall", "cancel"}:
            await release.wait()
        elif case == "combined":
            await asyncio.sleep(0.2)
        response = web.WebSocketResponse()
        try:
            await response.prepare(request)
        except (ConnectionResetError, AssertionError):
            return web.Response(status=499)
        if case == "stream_idle":
            await asyncio.sleep(0.45)
            await response.send_str("synthetic-event")
        await response.close()
        return response

    async def health(request):
        return web.Response(text="healthy")

    app = web.Application()
    app.router.add_get("/", upgrade)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    connector = aiohttp.TCPConnector(resolver=DelayedResolver(0.6 if case == "connect_stall" else 0.2 if case == "combined" else 0))
    borrowed = []
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        endpoint = f"http://synthetic.invalid:{runner.addresses[0][1]}"
        jar = aiohttp.CookieJar(unsafe=True)
        jar.update_cookies({"session": "synthetic-cookie"})
        async with aiohttp.ClientSession(connector=connector, cookie_jar=jar, headers={"X-Synthetic": "synthetic-header"}, timeout=aiohttp.ClientTimeout(total=7), trust_env=False) as source:
            bridge = AlarmBridge("synthetic", "synthetic") if kind == "base" else hub_module._HAAlarmBridge("synthetic", "synthetic", hass=hass)
            bridge._websession = source
            bridge.request_reconcile = MagicMock()
            if kind == "ha":
                def create(_hass, **options):
                    assert options.pop("auto_cleanup") is False
                    session = aiohttp.ClientSession(connector=source.connector, **options)
                    borrowed.append(session)
                    return session
                monkeypatch.setattr(hub_module, "async_create_clientsession", create)
            if case == "combined":
                # Exercise the actual reader too: the old aggregate deadline
                # would abort this 0.4-second handshake at 0.3 seconds.
                bridge.get = AsyncMock(return_value=SimpleNamespace(value="synthetic-token", metadata={"endpoint": endpoint}))
                reader = ws_module.WebSocketClient(bridge)
                reader._read_messages = AsyncMock(side_effect=asyncio.CancelledError)
                started = time.monotonic()
                with pytest.raises(asyncio.CancelledError):
                    async with asyncio.timeout(2):
                        await reader._event_reader()
                assert time.monotonic() - started > budget
                assert bridge.get.await_count == 1
                reader._read_messages.assert_awaited_once()
            elif case == "stream_idle":
                async with asyncio.timeout(2), bridge.ws_connect(endpoint + "/") as response:
                    assert await response.receive_str() == "synthetic-event"
            elif case == "cancel":
                async def connect():
                    async with bridge.ws_connect(endpoint + "/"):
                        pass
                task = asyncio.create_task(connect())
                await sent.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(2), bridge.ws_connect(endpoint + "/"):
                        pass
            assert source.closed is False
            assert connector.closed is False
            assert source.timeout.total == 7
            assert all(session.closed for session in borrowed)
            async with source.get(endpoint + "/health") as response:
                assert await response.text() == "healthy"
            if case != "connect_stall":
                assert observed == [("synthetic-header", "synthetic-cookie")]
    finally:
        release.set()
        await runner.cleanup()
        await connector.close()


async def test_ha_socket_session_borrows_actual_ha_connector(hass, monkeypatch):
    """Retain HA middleware/factory handling and leave the owning client open."""
    from_factory = hub_module.async_create_clientsession(hass, connector_owner=False)
    bridge = hub_module._HAAlarmBridge("synthetic", "synthetic", hass=hass)
    bridge._websession = from_factory
    captured = []

    @contextlib.asynccontextmanager
    async def timed(session, url, **kwargs):
        captured.append(session)
        assert session.connector is from_factory.connector
        assert session.cookie_jar is from_factory.cookie_jar
        assert dict(session.headers) == dict(from_factory.headers)
        assert session.timeout.connect == 10
        assert session.timeout.sock_read == 10
        assert session.timeout.total is None
        yield "synthetic-socket"

    monkeypatch.setattr(hub_module, "timed_websocket_connect", timed)
    try:
        async with bridge.ws_connect("wss://synthetic.invalid/") as response:
            assert response == "synthetic-socket"
        assert captured[0].closed
        assert not from_factory.closed
        assert not from_factory.connector.closed
    finally:
        from_factory.detach()


@pytest.mark.parametrize("kind", ["base", "ha"])
@pytest.mark.parametrize("state", ["missing", "closed"])
async def test_no_socket_client_is_created_from_unavailable_account_session(hass, monkeypatch, kind, state):
    """Reject an unavailable owner before borrowing any connection resources."""
    bridge = AlarmBridge("synthetic", "synthetic") if kind == "base" else hub_module._HAAlarmBridge("synthetic", "synthetic", hass=hass)
    bridge._websession = None if state == "missing" else MagicMock(closed=True)
    create = MagicMock(side_effect=AssertionError("No client should be created"))
    if kind == "base":
        monkeypatch.setattr(library.aiohttp, "ClientSession", create)
    else:
        monkeypatch.setattr(hub_module, "async_create_clientsession", create)
    with pytest.raises(library.NotInitialized):
        async with bridge.ws_connect("wss://synthetic.invalid/"):
            pass
    create.assert_not_called()


@pytest.mark.enable_socket
async def test_one_socket_cleanup_preserves_another_and_logs_no_stream_data(hass, caplog):
    """Close one borrowed client without disrupting another or tracing payloads."""
    secret = "synthetic-private-stream-payload"

    async def echo(request):
        response = web.WebSocketResponse()
        await response.prepare(request)
        async for message in response:
            if message.type == aiohttp.WSMsgType.TEXT:
                await response.send_str(message.data)
        return response

    async def health(request):
        return web.Response(text="healthy")

    app = web.Application()
    app.router.add_get("/socket", echo)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    source = hub_module.async_create_clientsession(hass, connector_owner=False)
    bridge = hub_module._HAAlarmBridge("synthetic", "synthetic", hass=hass)
    bridge._websession = source
    logger = "custom_components.alarmdotcom.websocket_timing"
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        base = f"http://127.0.0.1:{runner.addresses[0][1]}"
        with caplog.at_level(logging.DEBUG, logger=logger):
            async with bridge.ws_connect(base + "/socket?auth=" + secret) as second:
                async with bridge.ws_connect(base + "/socket?auth=" + secret) as first:
                    await first.send_str("first")
                    assert await first.receive_str() == "first"
                assert not second.closed
                before_payload = len([record for record in caplog.records if record.name == logger])
                await second.send_str(secret)
                assert await second.receive_str() == secret
                async with source.get(base + "/health") as response:
                    assert await response.text() == "healthy"
                assert len([record for record in caplog.records if record.name == logger]) == before_payload
        assert not source.closed
        output = "\n".join(record.getMessage() for record in caplog.records if record.name == logger)
        assert secret not in output
        assert "127.0.0.1" not in output
        assert "auth=" not in output
        assert output.count("outcome=connected") == 2
    finally:
        source.detach()
        await runner.cleanup()


@pytest.mark.enable_socket
@pytest.mark.parametrize("kind", ["base", "ha"])
async def test_upgrade_read_budget_is_inactivity_not_total_time(hass, monkeypatch, kind):
    """Allow a progressing upgrade to exceed the read budget in total."""
    for module in [library, hub_module]:
        monkeypatch.setattr(module, "WS_CONNECT_TIMEOUT_S", 0.3)
        monkeypatch.setattr(module, "WS_UPGRADE_READ_TIMEOUT_S", 0.3)
    finished = asyncio.Event()

    async def gradual_upgrade(reader, writer):
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            key_line = next(line for line in request.split(b"\r\n") if line.lower().startswith(b"sec-websocket-key:"))
            key = key_line.split(b":", 1)[1].strip()
            digest = hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11", usedforsecurity=False).digest()
            accept = base64.b64encode(digest)
            writer.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n")
            await writer.drain()
            await asyncio.sleep(0.2)
            writer.write(b"Connection: Upgrade\r\n")
            await writer.drain()
            await asyncio.sleep(0.2)
            writer.write(b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n")
            await writer.drain()
            await reader.read(1024)
        finally:
            writer.close()
            await writer.wait_closed()
            finished.set()

    server = await asyncio.start_server(gradual_upgrade, "127.0.0.1", 0)
    source = hub_module.async_create_clientsession(hass, connector_owner=False)
    bridge = AlarmBridge("synthetic", "synthetic") if kind == "base" else hub_module._HAAlarmBridge("synthetic", "synthetic", hass=hass)
    bridge._websession = source
    try:
        started = time.monotonic()
        async with asyncio.timeout(2), bridge.ws_connect(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/", heartbeat=None):
            assert time.monotonic() - started > 0.3
        await asyncio.wait_for(finished.wait(), timeout=2)
        assert not source.closed
    finally:
        source.detach()
        server.close()
        await server.wait_closed()


@pytest.mark.enable_socket
@pytest.mark.parametrize("kind", ["base", "ha"])
async def test_app_style_ping_policy_on_the_wire(hass, monkeypatch, kind):
    """Send no periodic client PING but reply to server PING with matching PONG."""
    pong_received = asyncio.Event()
    control_frames = []

    async def peer(request):
        response = web.WebSocketResponse(autoping=False)
        await response.prepare(request)
        await response.send_str("ready")
        async for message in response:
            if message.type == aiohttp.WSMsgType.PING:
                control_frames.append(("client_ping", message.data))
                await response.pong(message.data)
            elif message.type == aiohttp.WSMsgType.PONG:
                control_frames.append(("client_pong", message.data))
                pong_received.set()
            elif message.type == aiohttp.WSMsgType.TEXT:
                await response.ping(b"synthetic-server-challenge")
                await response.send_str("marker")
        return response

    app = web.Application()
    app.router.add_get("/", peer)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    source = hub_module.async_create_clientsession(hass, connector_owner=False)
    bridge = AlarmBridge("synthetic", "synthetic") if kind == "base" else hub_module._HAAlarmBridge("synthetic", "synthetic", hass=hass)
    bridge._websession = source
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        async with bridge.ws_connect(f"http://127.0.0.1:{runner.addresses[0][1]}/") as response:
            assert await response.receive_str() == "ready"
            # Flush any coalesced receive/heartbeat work before advancing time.
            for _ in range(8):
                await asyncio.sleep(0)
            loop = asyncio.get_running_loop()
            clock = loop.time
            # Advance beyond the previous 60s heartbeat without waiting in
            # real time. Restore the clock before closing any contexts.
            with monkeypatch.context() as clock_patch:
                clock_patch.setattr(loop, "time", lambda: clock() + 120)
                for _ in range(8):
                    await asyncio.sleep(0)
                await response.send_str("probe")
                assert await response.receive_str() == "marker"
                await asyncio.wait_for(pong_received.wait(), timeout=2)
                assert control_frames == [("client_pong", b"synthetic-server-challenge")]
                assert not response.closed
        assert not source.closed
    finally:
        source.detach()
        await runner.cleanup()
