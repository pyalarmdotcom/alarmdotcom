"""Regressions for short authenticated transports that immediately close."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from _pyalarmdotcomajax.websocket.client import MAX_RECONNECT_WAIT_S, WebSocketClient


@pytest.mark.asyncio
async def test_rejected_handshakes_keep_backoff_and_discard_token(monkeypatch):
    """Repeated policy closes must never reset retries on upgrade alone."""
    bridge = MagicMock()
    bridge.ws_connect.return_value.__aenter__.return_value.close_code = 1008
    client = WebSocketClient(bridge)
    waits = []

    async def authenticate():
        assert client._token is None
        client._token = "synthetic"
        client._ws_endpoint = "wss://example.invalid/ws"

    def delay(attempts):
        waits.append(attempts)
        if attempts == 4:
            raise asyncio.CancelledError
        return 0

    monkeypatch.setattr(client, "_authenticate", authenticate)
    monkeypatch.setattr(client, "_read_messages", AsyncMock())
    monkeypatch.setattr(client, "_retry_delay", delay)
    with pytest.raises(asyncio.CancelledError):
        await client._event_reader()
    assert waits == [1, 2, 3, 4]
    assert client.last_close_code == 1008
    assert client.retry_handshakes == 3
    assert client.policy_closures == 4
    assert client.handshake_timeouts == 0
    assert client.last_failure_stage == "event stream"
    assert client._token is None
    await client.async_stop()


@pytest.mark.parametrize("attempt", [1, 3, 10, 30, 10000])
def test_retry_delay_is_bounded(attempt):
    """Jitter must not erase the delay on a long outage."""
    ceiling = min(10 * attempt, MAX_RECONNECT_WAIT_S)
    assert ceiling // 2 <= WebSocketClient._retry_delay(attempt) <= ceiling


@pytest.mark.asyncio
@pytest.mark.parametrize("at_token", [True, False])
async def test_timeout_after_previous_policy_close(at_token, monkeypatch):
    """A previous close code must not be counted again during a timeout."""
    bridge = MagicMock()
    client = WebSocketClient(bridge)
    client.last_close_code = 1008
    client._token = "synthetic"
    client._ws_endpoint = "wss://example.invalid/ws"
    failure = TimeoutError("private-value")
    monkeypatch.setattr(client, "_authenticate", AsyncMock(side_effect=failure if at_token else None))
    bridge.ws_connect.return_value.__aenter__.side_effect = failure
    monkeypatch.setattr(client, "_retry_delay", MagicMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await client._event_reader()
    assert client.last_failure_stage == ("token fetch" if at_token else "handshake")
    assert client.last_failure_type == "TimeoutError"
    assert client.last_close_code == 1008
    assert client.policy_closures == 0
    assert client.handshake_timeouts == int(not at_token)
    await client.async_stop()
