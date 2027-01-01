# WebSocket connection budgets and phase timing

The Android socket clients use separate 10-second connect and read budgets, with no aggregate call deadline. The integration now applies the same budget policy: 10 seconds for connector/DNS/connection setup and a 10-second read-inactivity limit while waiting for upgrade response data. Headers that keep arriving within that interval can take longer than ten seconds in total, as with the app client. These are HTTP establishment limits; an idle established WebSocket is not disconnected by that HTTP read timer. aiohttp and OkHttp have different connection internals, so this is a timeout-policy match rather than identical DNS/TLS implementations.

The previous aggregate 10-second reader deadline is removed. Two individually acceptable phases may now complete even when their combined time exceeds ten seconds. A dedicated HA-created HTTP session shares the account session's connector, cookie jar and default headers, preserving HA's HTTP handling while keeping REST timeouts unchanged. The session is detached after its socket response closes; it does not close the shared connector. Connection failures still use the existing retry path.

For [issue #176](https://github.com/ibasebcast/ha-alarmdotcom/issues/176), the existing event-reader log identifies an overall handshake timeout but does not identify where connection establishment stalled. The integration now provides an opt-in DEBUG logger:

```yaml
logger:
  logs:
    custom_components.alarmdotcom.websocket_timing: debug
```

The same logger can be enabled temporarily using Home Assistant's logger action. No timing logs are emitted at the default log level. Capture one naturally occurring failure and recovery, then return this logger to `warning`. No account sign-in, panel operation or network change is required to enable the logger.

Example timing line, with synthetic numeric values:

```text
[WS TIMING] attempt=12 phase=upgrade_response elapsed=9.802s total=10.001s outcome=cancelled
```

The attempt number is an in-process counter, not an account/device ID. `elapsed` measures time in the named phase; `total` measures time since this connection attempt began. Completed-phase lines precede a single final outcome. Multiple `connection_setup` lines can occur around DNS; each line measures its own segment rather than a cumulative stage total.

| Phase | Meaning |
|---|---|
| `request_start` | The wrapper has started but aiohttp has not started its HTTP request |
| `request_preparation` | HTTP request preparation before connector events |
| `connector_wait` | Waiting for a free connection slot |
| `dns` | Hostname resolution is in progress |
| `connection_setup` | Connection creation, including TCP/TLS; DNS has a separate phase when aiohttp emits its resolution hooks |
| `request_send` | A connection is ready and the upgrade request headers are being sent |
| `upgrade_response` | Request headers were sent; waiting for the HTTP upgrade response |
| `upgrade_validation` | Response headers arrived; aiohttp is checking the WebSocket upgrade |

TCP and TLS are combined because aiohttp's public trace hooks do not expose separate milestones. The logger does not infer that a connection setup stall is specifically TLS or TCP. DNS cache hits may not emit a DNS resolution phase.

Outcomes are `connected`, `failed` or `cancelled`. An HTTP connect/read timeout reaches this wrapper as a failure; correlate it with the existing event-reader handshake failure message. Cancellation comes from stopping/unloading or an explicit caller deadline. The phase records distinguish those outcomes without printing exception messages. A connected outcome ends timing before the live event stream starts.

Only fixed phase/outcome labels, elapsed durations and a numeric counter are logged. Trace parameters, hostnames, URLs, query strings, headers, token values, payloads and exception messages are never inspected or printed by this logger. Other debug loggers have their own privacy characteristics; share only the timing lines and sanitized relevant event-reader lines. Ordinary REST requests on the shared session are excluded by a task-local attempt context, rather than identifying requests by URL.

This change fixes the aggregate deadline policy and adds observation. Automatic client PING is disabled by default, matching the inspected APK socket clients. Replies to server PING remain enabled. HTTP session keepalive, token rotation, authentication, retry policy and ownership of the account session/connector remain unchanged. Synthetic loopback regressions verify DNS/connector/upgrade stalls, success, cancellation and privacy; no live outage was captured to establish the cause of #176.

## Automatic ping policy

Both inspected APK SocketSession paths construct default OkHttp clients with `pingInterval=0`; their RealWebSocket classes schedule automatic PING only when that interval is nonzero. They still queue PONG replies for server PING. The integration now matches this default: `heartbeat=None`, `autoping=True`. The former injected 60-second PING/PONG watchdog is removed. A silent, idle transport is therefore not probed by that additional watchdog; normal server/socket errors, scheduled token rotation and ordinary session keepalive remain. This is separate from the HTTP connect/read-inactivity policy.
