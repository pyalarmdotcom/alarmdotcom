"""Trace stalled socket phases without logging any request or account data."""
import asyncio
import contextlib
import logging
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.abc import AbstractResolver

from custom_components.alarmdotcom import websocket_timing as timing
from custom_components.alarmdotcom.hub import AlarmHub, _HAAlarmBridge

LOGGER = timing.__name__
SECRET = "synthetic-token-never-log"
URL = f"wss://private-host.example.test/private-path?auth={SECRET}"


class PoisonParams:
    """Fail if a trace callback tries to read or stringify request parameters."""

    def __getattribute__(self, name):
        """Reject access to request parameters."""
        raise AssertionError("Request parameters must be ignored")

    def __str__(self):
        """Reject formatting request parameters."""
        raise AssertionError("Request parameters must be ignored")


def messages(caplog):
    """Extract only the integration's timing logger."""
    records = [record for record in caplog.records if record.name == LOGGER]
    phases = {"request_start", "request_preparation", "connector_wait", "dns",
              "connection_setup", "request_send", "upgrade_response", "upgrade_validation"}
    formats = {
        "[WS TIMING] attempt=%d phase=%s elapsed=%.3fs total=%.3fs",
        "[WS TIMING] attempt=%d phase=%s elapsed=%.3fs total=%.3fs outcome=%s",
    }
    for record in records:
        # Check stored arguments too: safe rendered text alone is insufficient.
        assert record.msg in formats
        assert isinstance(record.args, tuple)
        assert len(record.args) in (4, 5)
        assert type(record.args[0]) is int
        assert record.args[1] in phases
        assert type(record.args[2]) is float
        assert type(record.args[3]) is float
        if len(record.args) == 5:
            assert record.args[4] in {"connected", "failed", "cancelled"}
        assert record.exc_info is None
        assert record.stack_info is None
    return [record.getMessage() for record in records]


@pytest.mark.parametrize("phase", ["connector_wait", "dns", "connection_setup", "request_send", "upgrade_response", "upgrade_validation"])
async def test_failed_attempt_reports_current_phase_without_secrets(phase, caplog):
    """Preserve the stalled phase while discarding raw request and exception data."""
    session = MagicMock()

    @contextlib.asynccontextmanager
    async def connect(*args, **kwargs):
        context = timing._TraceContext(trace_request_ctx={"secret": SECRET})
        await timing._phase_callback(phase)(session, context, PoisonParams())
        raise RuntimeError(URL)
        yield

    session.ws_connect = connect
    with caplog.at_level(logging.DEBUG, logger=LOGGER), pytest.raises(RuntimeError, match=SECRET):
        async with timing.timed_websocket_connect(session, URL):
            pass
    output = messages(caplog)
    assert f"phase={phase}" in output[-1]
    assert "outcome=failed" in output[-1]
    assert all(value not in "\n".join(output) for value in [SECRET, "private-host", "private-path", "RuntimeError"])
    assert timing._CURRENT.get() is None


async def test_success_finishes_before_stream_and_resets_context(caplog):
    """Only handshake duration is measured; stream lifetime is not included."""
    session = MagicMock()
    response = MagicMock()
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    session.ws_connect.return_value = context
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        async with timing.timed_websocket_connect(session, URL, heartbeat=None, autoping=True) as result:
            assert result is response
            assert timing._CURRENT.get() is None
            assert "outcome=connected" in messages(caplog)[-1]
            # API calls and callbacks after a successful upgrade do not trace.
            trace_context = timing._TraceContext()
            await timing._phase_callback("dns")(session, trace_context, PoisonParams())
        assert len(messages(caplog)) == 1
    session.ws_connect.assert_called_once_with(URL, heartbeat=None, autoping=True)
    context.__aexit__.assert_awaited_once()


async def test_deadline_reports_cancellation_in_active_phase(caplog):
    """An outer reader timeout cancels the connection; retain that phase."""
    session = MagicMock()
    late_context = None

    @contextlib.asynccontextmanager
    async def connect(*args, **kwargs):
        nonlocal late_context
        late_context = timing._TraceContext()
        await timing._phase_callback("dns")(session, late_context, PoisonParams())
        await asyncio.Event().wait()
        yield

    session.ws_connect = connect
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01), timing.timed_websocket_connect(session, URL):
                pass
        assert "phase=dns" in messages(caplog)[-1]
        assert "outcome=cancelled" in messages(caplog)[-1]
        count = len(messages(caplog))
        # DNS work can finish after its waiter was cancelled; suppress late logs.
        await timing._phase_callback("connection_setup")(session, late_context, PoisonParams())
        assert len(messages(caplog)) == count
    assert timing._CURRENT.get() is None


async def test_unrelated_http_request_does_not_trace(caplog):
    """The shared session must not trace REST calls or their request contexts."""
    context = timing._TraceContext(trace_request_ctx={"secret": SECRET})
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        await timing._phase_callback("dns")(MagicMock(), context, PoisonParams())
    assert messages(caplog) == []


async def test_hub_keeps_rest_session_timeout_unchanged(hass):
    """Use the HA session factory rather than mutating existing session hooks."""
    entry = MagicMock(data={"username": "synthetic", "password": "synthetic"})
    hub = AlarmHub(hass, entry)
    with patch("custom_components.alarmdotcom.hub.async_create_clientsession") as create:
        hub.api._session_factory()
    assert create.call_args.kwargs["connector_owner"] is False
    assert "trace_configs" not in create.call_args.kwargs
    assert "timeout" not in create.call_args.kwargs


async def test_ha_bridge_disables_client_ping_and_preserves_server_pong(hass):
    """Disable automatic PINGs, retain automatic PONG replies and phase timing."""
    bridge = _HAAlarmBridge("synthetic", "synthetic", hass=hass)
    bridge._websession = MagicMock(closed=False)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value="socket")
    context.__aexit__ = AsyncMock(return_value=False)
    socket_session = MagicMock()
    with patch("custom_components.alarmdotcom.hub.timed_websocket_connect", return_value=context) as connect, patch("custom_components.alarmdotcom.hub.async_create_clientsession", return_value=socket_session) as create:
        async with bridge.ws_connect(URL) as response:
            assert response == "socket"
    agent = bridge.build_request_headers()["headers"]["User-Agent"]
    assert agent.startswith("ha-alarmdotcom/")
    connect.assert_called_once_with(
        socket_session, URL, heartbeat=None, autoping=True, origin="https://www.alarm.com",
        headers={"User-Agent": agent},
    )
    options = create.call_args.kwargs
    assert options["timeout"].connect == 10
    assert options["timeout"].sock_connect == 10
    assert options["timeout"].sock_read == 10
    assert options["timeout"].total is None
    assert options["cookie_jar"] is bridge._websession.cookie_jar
    assert options["headers"] is bridge._websession.headers
    assert options["connector_owner"] is False
    assert options["auto_cleanup"] is False
    assert isinstance(options["trace_configs"][0], aiohttp.TraceConfig)
    socket_session.detach.assert_called_once()
    bridge._websession.detach.assert_not_called()


class SyntheticResolver(AbstractResolver):
    """Resolve only a synthetic hostname locally, optionally blocking DNS."""

    def __init__(self, *, blocked=False):
        self.blocked = blocked
        self.release = asyncio.Event()

    async def resolve(self, host, port=0, family=socket.AF_INET):
        """Return a loopback address without external DNS."""
        if self.blocked:
            await self.release.wait()
        return [{"hostname": host, "host": "127.0.0.1", "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0}]

    async def close(self):
        """Release a blocked synthetic lookup."""
        self.release.set()


@pytest.mark.enable_socket
@pytest.mark.parametrize("stall", ["dns", "upgrade", "none"])
async def test_real_aiohttp_phase_events_on_loopback(stall, caplog):
    """Exercise actual trace signals against synthetic local connections."""
    resolver = SyntheticResolver(blocked=stall == "dns")
    release = asyncio.Event()

    async def upgrade(request):
        if stall == "upgrade":
            await release.wait()
        response = web.WebSocketResponse()
        try:
            await response.prepare(request)
        except (ConnectionResetError, AssertionError):
            return web.Response(status=499)
        await response.close()
        return response

    app = web.Application()
    app.router.add_get("/private-path", upgrade)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    connector = aiohttp.TCPConnector(resolver=resolver, use_dns_cache=False)
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        url = f"http://private-host.invalid:{runner.addresses[0][1]}/private-path?auth={SECRET}"
        async with aiohttp.ClientSession(connector=connector, trace_configs=[timing.create_websocket_trace_config()], trust_env=False) as session:
            with caplog.at_level(logging.DEBUG, logger=LOGGER):
                try:
                    async with asyncio.timeout(0.05 if stall != "none" else 2), timing.timed_websocket_connect(session, url):
                        pass
                except TimeoutError:
                    assert stall != "none"
            result = messages(caplog)
            expected = {"dns": "dns", "upgrade": "upgrade_response", "none": "upgrade_validation"}[stall]
            assert f"phase={expected}" in result[-1]
            assert ("outcome=connected" if stall == "none" else "outcome=cancelled") in result[-1]
            assert all(value not in "\n".join(result) for value in [SECRET, "private-host", "private-path", "auth="])
    finally:
        resolver.release.set()
        release.set()
        await runner.cleanup()
        await connector.close()


async def test_concurrent_attempts_keep_separate_counters_and_phases(caplog):
    """Do not mix two account-independent socket attempts on the same loop."""
    session = MagicMock()
    release = asyncio.Event()
    both_started = asyncio.Event()
    contexts = []

    @contextlib.asynccontextmanager
    async def connect(url, **kwargs):
        context = timing._TraceContext()
        contexts.append(context)
        phase = "dns" if len(contexts) == 1 else "upgrade_response"
        await timing._phase_callback(phase)(session, context, PoisonParams())
        if len(contexts) == 2:
            both_started.set()
        await release.wait()
        raise RuntimeError(SECRET)
        yield

    session.ws_connect = connect

    async def attempt():
        with pytest.raises(RuntimeError, match=SECRET):
            async with timing.timed_websocket_connect(session, URL):
                pass
        assert timing._CURRENT.get() is None

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        tasks = [asyncio.create_task(attempt()) for _ in range(2)]
        try:
            await both_started.wait()
        finally:
            release.set()
            await asyncio.gather(*tasks)
    assert contexts[0].timing.attempt != contexts[1].timing.attempt
    output = messages(caplog)
    for context, phase in zip(contexts, ["dns", "upgrade_response"], strict=True):
        matching = [line for line in output if f"attempt={context.timing.attempt} " in line and "outcome=" in line]
        assert len(matching) == 1
        assert f"phase={phase}" in matching[0]
    assert SECRET not in "\n".join(output)


@pytest.mark.enable_socket
async def test_real_connector_queue_is_reported(caplog):
    """A saturated connector has a distinct phase from DNS or upgrade waiting."""
    occupied = asyncio.Event()
    release = asyncio.Event()

    async def hold(request):
        occupied.set()
        await release.wait()
        return web.Response(text="synthetic")

    app = web.Application()
    app.router.add_get("/hold", hold)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        base = f"http://127.0.0.1:{runner.addresses[0][1]}"
        connector = aiohttp.TCPConnector(limit=1)
        async with aiohttp.ClientSession(connector=connector, trace_configs=[timing.create_websocket_trace_config()], trust_env=False) as session:
            async def occupy():
                async with session.get(base + "/hold") as response:
                    await response.read()
            with caplog.at_level(logging.DEBUG, logger=LOGGER):
                task = asyncio.create_task(occupy())
                try:
                    await occupied.wait()
                    assert messages(caplog) == []
                    with pytest.raises(TimeoutError):
                        async with asyncio.timeout(0.02), timing.timed_websocket_connect(session, base + "/synthetic?auth=" + SECRET):
                            pass
                    assert "phase=connector_wait" in messages(caplog)[-1]
                    assert "outcome=cancelled" in messages(caplog)[-1]
                finally:
                    release.set()
                    await task
    finally:
        release.set()
        await runner.cleanup()


async def test_elapsed_values_use_only_monotonic_clock(monkeypatch, caplog):
    """Provide numeric per-phase and total timings without wall clock metadata."""
    clock = iter([10.25, 10.75])
    monkeypatch.setattr(timing, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    tracker = timing._HandshakeTiming(attempt=123, started=10.0, phase_started=10.0)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        tracker.advance("dns")
        tracker.finish("cancelled")
    assert messages(caplog) == [
        "[WS TIMING] attempt=123 phase=request_start elapsed=0.250s total=0.250s",
        "[WS TIMING] attempt=123 phase=dns elapsed=0.500s total=0.750s outcome=cancelled",
    ]


@pytest.mark.enable_socket
@pytest.mark.parametrize("outcome", ["connected", "http_error", "redirect_loop"])
async def test_redirects_and_private_headers_never_enter_log_records(outcome, caplog):
    """Exercise real URL/header-bearing trace events and handshake exceptions."""
    observed = []

    async def initial(request):
        observed.append(request.headers["Authorization"])
        return web.Response(status=302, headers={
            "Location": "/private-target?redirect-token=" + SECRET,
            "X-Private-Redirect": SECRET,
        })

    async def target(request):
        observed.append(request.headers["X-Private-Account"])
        if outcome == "redirect_loop":
            return web.Response(status=302, headers={"Location": "/private-start?auth=" + SECRET})
        if outcome == "http_error":
            return web.Response(status=401, headers={"X-Private-Response": SECRET}, text=SECRET)
        response = web.WebSocketResponse()
        response.headers["X-Private-Response"] = SECRET
        response.set_cookie("private-cookie", SECRET)
        await response.prepare(request)
        await response.close()
        return response

    app = web.Application()
    app.router.add_get("/private-start", initial)
    app.router.add_get("/private-target", target)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}/private-start?auth={SECRET}"
        async with aiohttp.ClientSession(trace_configs=[timing.create_websocket_trace_config()], trust_env=False) as session:
            headers = {"Authorization": "Bearer " + SECRET, "Cookie": "session=" + SECRET,
                       "X-Private-Account": SECRET}
            with caplog.at_level(logging.DEBUG, logger=LOGGER):
                if outcome == "connected":
                    async with timing.timed_websocket_connect(session, url, headers=headers):
                        pass
                else:
                    expected = aiohttp.TooManyRedirects if outcome == "redirect_loop" else aiohttp.WSServerHandshakeError
                    with pytest.raises(expected) as error:
                        async with timing.timed_websocket_connect(session, url, headers=headers):
                            pass
                    assert SECRET in str(error.value.request_info.real_url)
            output = "\n".join(messages(caplog))
            assert observed
            assert all(SECRET in value for value in observed)
            for private in [SECRET, "127.0.0.1", "private-start", "private-target", "Authorization",
                            "Cookie", "Bearer", "X-Private", "auth=", "redirect-token", "http://"]:
                assert private not in output
            assert ("outcome=connected" if outcome == "connected" else "outcome=failed") in output
            assert timing._CURRENT.get() is None
    finally:
        await runner.cleanup()


async def test_warning_level_emits_no_timing_logs(caplog):
    """Leave phase timing disabled unless its DEBUG logger is enabled."""
    session = MagicMock()
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value="socket")
    context.__aexit__ = AsyncMock(return_value=False)
    session.ws_connect.return_value = context
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        async with timing.timed_websocket_connect(session, URL):
            pass
    assert messages(caplog) == []
