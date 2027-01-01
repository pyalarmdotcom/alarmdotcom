"""Token publication must belong to the current request and account session."""
# isort: skip_file
import custom_components.alarmdotcom  # noqa: F401

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from _pyalarmdotcomajax import AlarmBridge
from _pyalarmdotcomajax.exceptions import AuthenticationFailed, OtpRequired, SessionExpired, UnexpectedResponse
from _pyalarmdotcomajax.websocket.client import WebSocketClient


def make_client():
    """Provide a synthetic account with the real repair-lock contract."""
    bridge = MagicMock(_login_generation=0, _login_lock=asyncio.Lock())
    return WebSocketClient(bridge)


def response(value):
    """Build a synthetic web-token response without credentials."""
    return SimpleNamespace(value=value, metadata={"endpoint": "wss://synthetic.invalid/events"})


async def test_account_repair_during_token_fetch_cannot_publish_old_credentials():
    """Reject a response that crosses a completed login repair."""
    client = make_client()
    started, release = asyncio.Event(), asyncio.Event()

    async def fetch(**kwargs):
        started.set()
        await release.wait()
        return response("synthetic-old-session")

    client._bridge.get = AsyncMock(side_effect=fetch)
    task = asyncio.create_task(client._authenticate())
    await started.wait()
    client._bridge._login_generation += 1
    release.set()
    with pytest.raises(SessionExpired):
        await task
    assert client._token is None
    assert client._ws_endpoint is None


async def test_token_response_during_in_progress_login_is_not_publishable():
    """Reject old-session data before the repair epoch has advanced."""
    client = make_client()
    client._bridge.get = AsyncMock(return_value=response("synthetic-before-login-finishes"))
    async with client._bridge._login_lock:
        with pytest.raises(SessionExpired):
            await client._authenticate()
    assert client._token is None
    assert client._ws_endpoint is None


async def test_newer_token_request_wins_over_late_older_response():
    """Publish the latest request rather than whichever response finishes last."""
    client = make_client()
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def fetch(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            return response("synthetic-older")
        return response("synthetic-newer")

    client._bridge.get = AsyncMock(side_effect=fetch)
    old = asyncio.create_task(client._authenticate())
    await started.wait()
    await client._authenticate()
    release.set()
    with pytest.raises(UnexpectedResponse):
        await old
    assert client._token == "synthetic-newer"


async def test_stale_error_does_not_discard_a_new_session_token():
    """A rejected old response must not erase newer valid credentials."""
    client = make_client()
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def fetch(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            return response("synthetic-stale")
        return response("synthetic-current")

    client._bridge.get = AsyncMock(side_effect=fetch)
    old = asyncio.create_task(client._authenticate())
    await started.wait()
    client._bridge._login_generation += 1
    await client._authenticate()
    release.set()
    with pytest.raises((SessionExpired, UnexpectedResponse)):
        await old
    assert client._token == "synthetic-current"


async def test_current_session_response_still_publishes_complete_pair():
    """Preserve ordinary successful token retrieval."""
    client = make_client()
    client._bridge.get = AsyncMock(return_value=response("synthetic-current"))
    await client._authenticate()
    assert client._token == "synthetic-current"
    assert client._ws_endpoint == "wss://synthetic.invalid/events"


async def test_reader_retries_token_after_session_repair_without_connecting_stale_pair(monkeypatch):
    """Drive the actual reader past a login repair before any socket upgrade."""
    client = make_client()
    calls = 0

    async def fetch(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            client._bridge._login_generation += 1
            return response("synthetic-old-context")
        return response("synthetic-new-context")

    client._bridge.get = AsyncMock(side_effect=fetch)
    client._bridge.ws_connect.return_value.__aenter__.side_effect = asyncio.CancelledError
    monkeypatch.setattr(client, "_retry_delay", lambda _attempts: 0)
    try:
        with pytest.raises(asyncio.CancelledError):
            await client._event_reader()
        assert calls == 2
        assert client._bridge.ws_connect.call_count == 1
        url = client._bridge.ws_connect.call_args.args[0]
        assert "synthetic-new-context" in url
        assert "synthetic-old-context" not in url
        client._bridge._repair_session.assert_not_called()
    finally:
        await client.async_stop()


async def test_real_account_repair_fences_an_old_http_response_until_login_completes():
    """Exercise the actual single-flight repair lock, not just an epoch assignment."""
    client = make_client()
    bridge = client._bridge
    bridge._login_retry_at = 0
    bridge._last_login_error = None
    bridge.session_repair_attempts = 0
    token_started, token_release = asyncio.Event(), asyncio.Event()
    login_started, login_release = asyncio.Event(), asyncio.Event()

    async def fetch(**kwargs):
        token_started.set()
        await token_release.wait()
        return response("synthetic-old-session")

    async def login():
        login_started.set()
        await login_release.wait()

    bridge.get = AsyncMock(side_effect=fetch)
    bridge._auth_controller.login = AsyncMock(side_effect=login)
    old = asyncio.create_task(client._authenticate())
    await token_started.wait()
    repair = asyncio.create_task(AlarmBridge._repair_session(bridge, 0))
    try:
        await login_started.wait()
        token_release.set()
        with pytest.raises(SessionExpired):
            await old
        assert client._token is None
    finally:
        login_release.set()
        await asyncio.gather(old, repair, return_exceptions=True)
    assert bridge._login_generation == 1
    assert bridge.session_repair_attempts == 1
    bridge.get = AsyncMock(return_value=response("synthetic-current-session"))
    await client._authenticate()
    assert client._token == "synthetic-current-session"
    bridge._auth_controller.login.assert_awaited_once()


async def test_failed_newer_request_does_not_revive_an_older_token():
    """Latest-request failure must not fall back to a late obsolete response."""
    client = make_client()
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def fetch(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            return response("synthetic-older")
        return response(None)

    client._bridge.get = AsyncMock(side_effect=fetch)
    old = asyncio.create_task(client._authenticate())
    await started.wait()
    with pytest.raises(UnexpectedResponse):
        await client._authenticate()
    release.set()
    with pytest.raises(UnexpectedResponse):
        await old
    assert client._token is None
    assert client._ws_endpoint is None
    client._bridge.ws_connect.assert_not_called()


@pytest.mark.parametrize("change", ["completed_repair", "repair_in_progress", "newer_request"])
async def test_upgrade_cannot_promote_a_token_whose_context_changed(change, monkeypatch):
    """A context switch during the upgrade must close it before reading events."""
    client = make_client()
    bridge = client._bridge
    bridge.get = AsyncMock(side_effect=[response("synthetic-before-upgrade"), response("synthetic-newer")])

    async def upgrade(*_args):
        if change == "completed_repair":
            bridge._login_generation += 1
        elif change == "repair_in_progress":
            await bridge._login_lock.acquire()
        else:
            await client._authenticate()
        return MagicMock(close_code=1000)

    bridge.ws_connect.return_value.__aenter__.side_effect = upgrade
    read = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(client, "_read_messages", read)
    monkeypatch.setattr(client, "_retry_delay", MagicMock(side_effect=asyncio.CancelledError))
    try:
        with pytest.raises(asyncio.CancelledError):
            await client._event_reader()
        read.assert_not_called()
        bridge.ws_connect.return_value.__aexit__.assert_awaited_once()
        assert client._token == ("synthetic-newer" if change == "newer_request" else None)
    finally:
        if bridge._login_lock.locked():
            bridge._login_lock.release()
        await client.async_stop()


@pytest.mark.parametrize("failure", ["otp", "authentication"])
async def test_obsolete_failure_does_not_override_a_newer_success(failure):
    """Late old-session errors must not retire a successfully refreshed context."""
    client = make_client()
    started, release = asyncio.Event(), asyncio.Event()
    error = OtpRequired([]) if failure == "otp" else AuthenticationFailed("synthetic-old-error")
    calls = 0

    async def fetch(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            raise error
        return response("synthetic-current")

    client._bridge.get = AsyncMock(side_effect=fetch)
    old = asyncio.create_task(client._authenticate())
    await started.wait()
    await client._authenticate()
    release.set()
    with pytest.raises(UnexpectedResponse):
        await old
    assert client._token == "synthetic-current"


@pytest.mark.parametrize("repair_advanced_epoch", [False, True])
async def test_current_otp_requirement_is_never_hidden_by_context_guards(repair_advanced_epoch):
    """Only obsolete errors are fenced; current MFA still requires reauthentication."""
    client = make_client()
    error = OtpRequired([])
    async def fetch(**kwargs):
        if repair_advanced_epoch:
            client._bridge._login_generation += 1
        raise error

    client._bridge.get = AsyncMock(side_effect=fetch)
    with pytest.raises(OtpRequired) as raised:
        await client._authenticate()
    assert raised.value is error
    assert client._token is None
