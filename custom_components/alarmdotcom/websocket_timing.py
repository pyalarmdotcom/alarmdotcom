"""Privacy-safe timing of WebSocket connection phases using public aiohttp hooks."""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)
_ATTEMPTS = itertools.count(1)
_CURRENT: ContextVar[_HandshakeTiming | None] = ContextVar("alarmdotcom_ws_timing", default=None)


@dataclass
class _HandshakeTiming:
    """Retain only a numeric attempt counter, fixed phase names and clocks."""

    attempt: int = field(default_factory=lambda: next(_ATTEMPTS))
    started: float = field(default_factory=time.monotonic)
    phase_started: float = field(default_factory=time.monotonic)
    phase: str = "request_start"
    active: bool = True

    def advance(self, phase: str) -> None:
        """Record the completed phase without reading request data."""
        if not self.active:
            return
        now = time.monotonic()
        _LOGGER.debug("[WS TIMING] attempt=%d phase=%s elapsed=%.3fs total=%.3fs",
                      self.attempt, self.phase, now - self.phase_started, now - self.started)
        self.phase = phase
        self.phase_started = now

    def finish(self, outcome: str) -> None:
        """Report the last active phase once, including cancellation by a deadline."""
        if not self.active:
            return
        now = time.monotonic()
        self.active = False
        _LOGGER.debug("[WS TIMING] attempt=%d phase=%s elapsed=%.3fs total=%.3fs outcome=%s",
                      self.attempt, self.phase, now - self.phase_started, now - self.started, outcome)


class _TraceContext(SimpleNamespace):
    """Associate traces with the current socket attempt, never a URL filter."""

    def __init__(self, *, trace_request_ctx: object = None) -> None:
        timing = _CURRENT.get()
        super().__init__(timing=timing if timing is not None and timing.active else None)


def _phase_callback(phase: str) -> Callable[..., Awaitable[None]]:
    """Build a callback which ignores session, URL, host, headers and payloads."""
    async def callback(_session: aiohttp.ClientSession, context: SimpleNamespace, _params: object) -> None:
        if isinstance(timing := context.timing, _HandshakeTiming):
            timing.advance(phase)
    return callback


def create_websocket_trace_config() -> aiohttp.TraceConfig:
    """Trace only requests inside a socket handshake's task-local context."""
    config = aiohttp.TraceConfig(trace_config_ctx_factory=_TraceContext)
    config.on_request_start.append(_phase_callback("request_preparation"))
    config.on_connection_queued_start.append(_phase_callback("connector_wait"))
    config.on_connection_queued_end.append(_phase_callback("connection_setup"))
    config.on_connection_create_start.append(_phase_callback("connection_setup"))
    config.on_dns_resolvehost_start.append(_phase_callback("dns"))
    config.on_dns_resolvehost_end.append(_phase_callback("connection_setup"))
    config.on_connection_reuseconn.append(_phase_callback("request_send"))
    config.on_connection_create_end.append(_phase_callback("request_send"))
    config.on_request_headers_sent.append(_phase_callback("upgrade_response"))
    config.on_request_end.append(_phase_callback("upgrade_validation"))
    return config


@contextlib.asynccontextmanager
async def timed_websocket_connect(
    session: aiohttp.ClientSession, url: str, **kwargs: Any,
) -> AsyncIterator[aiohttp.ClientWebSocketResponse]:
    """Time connection establishment, leaving the stream and its lifecycle intact."""
    timing = _HandshakeTiming()
    context_token = _CURRENT.set(timing)
    context_active = True
    try:
        async with session.ws_connect(url, **kwargs) as response:
            timing.finish("connected")
            _CURRENT.reset(context_token)
            context_active = False
            yield response
    except asyncio.CancelledError:
        timing.finish("cancelled")
        raise
    except Exception:
        timing.finish("failed")
        raise
    finally:
        if context_active:
            _CURRENT.reset(context_token)
