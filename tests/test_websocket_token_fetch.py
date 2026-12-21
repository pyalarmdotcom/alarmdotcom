"""Token retrieval must succeed before a WebSocket handshake can begin."""
from __future__ import annotations

# isort: skip_file
import custom_components.alarmdotcom  # noqa: F401

import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from _pyalarmdotcomajax.exceptions import AuthenticationFailed, OtpRequired, ServiceUnavailable, UnexpectedResponse
from _pyalarmdotcomajax.websocket import client as ws_module
from _pyalarmdotcomajax.websocket.client import WebSocketClient, WebSocketState

ENDPOINT = "wss://socket.example.test"
TOKEN = "synthetic-fresh-token"
BAD_RESPONSES = [
    SimpleNamespace(value=value, metadata={"endpoint": ENDPOINT})
    for value in [None, "", " \t\n", False, 123, [], {}]
] + [
    SimpleNamespace(value=TOKEN, metadata=metadata)
    for metadata in [None, {}, {"endpoint": None}, {"endpoint": ""}, {"endpoint": "  "}, {"endpoint": 123}]
]


def make_client():
    """Seed stale credentials to ensure a failure cannot reuse them."""
    client = WebSocketClient(MagicMock())
    client._token = "synthetic-stale-token"
    client._ws_endpoint = "wss://stale.example.test"
    return client


@pytest.mark.parametrize("response", BAD_RESPONSES)
async def test_invalid_token_response_never_connects_and_retries(response, monkeypatch):
    """Drive the real reader from invalid metadata to one fresh handshake."""
    await assert_reader_recovers(response, monkeypatch)


@pytest.mark.parametrize("failure", [ServiceUnavailable("synthetic-secret"), UnexpectedResponse("synthetic-secret")])
async def test_failed_token_fetch_never_connects_and_retries(failure, monkeypatch, caplog):
    """Transient token failures use backoff and do not become fatal errors."""
    with caplog.at_level("DEBUG", logger=ws_module.__name__):
        await assert_reader_recovers(failure, monkeypatch)
    assert "synthetic-secret" not in caplog.text
    assert "Fatal Error" not in caplog.text
    assert "token fetch failed" in caplog.text


async def assert_reader_recovers(first_result, monkeypatch):
    """Keep rejected tokens out of the connection context."""
    client = make_client()
    valid = SimpleNamespace(value=TOKEN, metadata={"endpoint": ENDPOINT})
    client._bridge.get = AsyncMock(side_effect=[first_result, valid])
    client._set_state = MagicMock(wraps=client._set_state)
    monkeypatch.setattr(ws_module.WebSocketClient, "_retry_delay", staticmethod(lambda _attempts: 0))
    connections = []

    @contextlib.asynccontextmanager
    async def connect(url):
        connections.append(url)
        # A handshake is permitted only after the second, valid token fetch.
        assert client._bridge.get.await_count == 2
        yield MagicMock()

    client._bridge.ws_connect = connect
    client._read_messages = AsyncMock(side_effect=asyncio.CancelledError)
    try:
        with pytest.raises(asyncio.CancelledError):
            await client._event_reader()
    finally:
        pending = list(client._background_tasks)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    assert connections == [f"{ENDPOINT}/?f=1&auth={TOKEN}"]
    states = [call.args[0] for call in client._set_state.call_args_list]
    assert WebSocketState.DISCONNECTED in states
    assert WebSocketState.WAITING in states
    assert states[-2:] == [WebSocketState.RECONNECTED, WebSocketState.DISCONNECTED]


@pytest.mark.parametrize("failure", [ServiceUnavailable("synthetic"), UnexpectedResponse("synthetic"), asyncio.CancelledError()])
async def test_authentication_clears_stale_state_on_failure(failure):
    """No credentials from the previous socket survive a failed fetch."""
    client = make_client()
    client._bridge.get = AsyncMock(side_effect=failure)
    with pytest.raises(type(failure)):
        await client._authenticate()
    assert client._token is None
    assert client._ws_endpoint is None
    client._bridge.ws_connect.assert_not_called()


async def test_valid_token_and_endpoint_are_committed_together():
    """Keep opaque successful token data unchanged."""
    client = make_client()
    client._bridge.get = AsyncMock(return_value=SimpleNamespace(value=TOKEN, metadata={"endpoint": ENDPOINT}))
    await client._authenticate()
    assert client._token == TOKEN
    assert client._ws_endpoint == ENDPOINT
    client._bridge.get.assert_awaited_once_with(path="websockets/token", id=None, mini_response=True)


async def test_otp_required_still_propagates_without_a_connection():
    """A missing user verification step must not enter the ordinary retry loop."""
    client = make_client()
    client._bridge.get = AsyncMock(side_effect=OtpRequired([]))
    with pytest.raises(OtpRequired):
        await client._event_reader()
    client._bridge.ws_connect.assert_not_called()
    assert client._token is None
    assert client._ws_endpoint is None


async def test_authentication_rejection_does_not_start_a_connection(monkeypatch):
    """Preserve the existing auth retry path without attempting an invalid socket."""
    client = make_client()
    client._bridge.get = AsyncMock(side_effect=[AuthenticationFailed("synthetic"), asyncio.CancelledError()])
    monkeypatch.setattr(ws_module.WebSocketClient, "_retry_delay", staticmethod(lambda _attempts: 0))
    with pytest.raises(asyncio.CancelledError):
        await client._event_reader()
    client._bridge.ws_connect.assert_not_called()


async def test_repeated_failed_fetches_never_open_a_socket(monkeypatch):
    """Keep retrying token retrieval without using cached socket credentials."""
    client = make_client()
    client._bridge.get = AsyncMock(side_effect=[
        ServiceUnavailable("synthetic"), BAD_RESPONSES[0],
        UnexpectedResponse("synthetic"), asyncio.CancelledError(),
    ])
    monkeypatch.setattr(ws_module.WebSocketClient, "_retry_delay", staticmethod(lambda _attempts: 0))
    with pytest.raises(asyncio.CancelledError):
        await client._event_reader()
    assert client._bridge.get.await_count == 4
    client._bridge.ws_connect.assert_not_called()
    assert client._token is None
    assert client._ws_endpoint is None


@pytest.mark.parametrize("bad_result", [
    ServiceUnavailable("synthetic"), UnexpectedResponse("synthetic"),
    SimpleNamespace(value=None, metadata={"endpoint": ENDPOINT}),
    SimpleNamespace(value=" \t", metadata={"endpoint": ENDPOINT}),
])
async def test_failed_token_during_planned_rotation_never_connects(bad_result, monkeypatch):
    """Retire the old socket and skip an invalid replacement until recovery."""
    client = make_client()
    initial = SimpleNamespace(value="synthetic-initial-token", metadata={"endpoint": ENDPOINT})
    recovered = SimpleNamespace(value=TOKEN, metadata={"endpoint": ENDPOINT})
    client._bridge.get = AsyncMock(side_effect=[initial, bad_result, recovered])
    monkeypatch.setattr(ws_module, "WS_TOKEN_LIFETIME_S", 0.01)
    monkeypatch.setattr(ws_module.WebSocketClient, "_retry_delay", staticmethod(lambda _attempts: 0))
    connections = []
    closed = []

    @contextlib.asynccontextmanager
    async def connect(url):
        connections.append(url)
        if len(connections) == 2:
            assert client._bridge.get.await_count == 3
            assert len(closed) == 1
        try:
            yield MagicMock()
        finally:
            closed.append(url)

    async def read(_socket):
        if len(connections) == 1:
            await asyncio.Event().wait()
        raise asyncio.CancelledError

    client._bridge.ws_connect = connect
    client._read_messages = read
    try:
        with pytest.raises(asyncio.CancelledError):
            await client._event_reader()
    finally:
        pending = list(client._background_tasks)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    assert connections == [
        f"{ENDPOINT}/?f=1&auth=synthetic-initial-token",
        f"{ENDPOINT}/?f=1&auth={TOKEN}",
    ]
    assert closed == connections


@pytest.mark.parametrize("cancel", [False, True])
async def test_stalled_or_cancelled_fetch_never_starts_handshake(cancel, monkeypatch):
    """Abort a pending token request without connecting with old credentials."""
    client = make_client()
    started = asyncio.Event()

    async def fetch(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    client._bridge.get = AsyncMock(side_effect=fetch)
    if cancel:
        task = asyncio.create_task(client._event_reader())
        await started.wait()
        task.cancel()
    else:
        # After the first timed-out fetch, cancel the retry to stop the loop.
        calls = 0

        async def fetch_once(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise asyncio.CancelledError
            await fetch()

        client._bridge.get.side_effect = fetch_once
        monkeypatch.setattr(ws_module, "WS_TOKEN_FETCH_TIMEOUT_S", 0.01)
        monkeypatch.setattr(ws_module.WebSocketClient, "_retry_delay", staticmethod(lambda _attempts: 0))
        task = asyncio.create_task(client._event_reader())
    with pytest.raises(asyncio.CancelledError):
        await task
    client._bridge.ws_connect.assert_not_called()
    assert client._token is None
    assert client._ws_endpoint is None


async def test_repeated_failure_warning_reports_stage_without_payload(monkeypatch, caplog):
    """A warning should identify the failing phase without exposing response text."""
    client = make_client()
    client._bridge.get = AsyncMock(
        side_effect=[TimeoutError(TOKEN) for _ in range(10)] + [asyncio.CancelledError()]
    )
    monkeypatch.setattr(ws_module.WebSocketClient, "_retry_delay", staticmethod(lambda _attempts: 0))
    with pytest.raises(asyncio.CancelledError):
        await client._event_reader()
    assert "Last failure during token fetch (TimeoutError)" in caplog.text
    assert TOKEN not in caplog.text
    client._bridge.ws_connect.assert_not_called()
