// Exercise the real card lifecycle without a camera or browser credentials.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");

function loadCard() {
  const timers = new Map();
  const delays = new Map();
  const clock = { now: 1000000 };
  let serial = 0;
  let Card;
  const listeners = new Map();
  const document = {
    addEventListener: (name, fn) => listeners.set(name, fn),
    removeEventListener: (name, fn) => { if (listeners.get(name) === fn) listeners.delete(name); },
  };
  const context = {
    HTMLElement: class {}, document, console,
    Date: class extends Date { static now() { return clock.now; } },
    performance: { now: () => clock.now },
    setTimeout: (fn, delay) => { timers.set(++serial, fn); delays.set(serial, delay); return serial; },
    clearTimeout: (id) => timers.delete(id),
    clearInterval: () => {},
    customElements: { get: () => undefined, define: (_name, cls) => { Card = cls; } },
  };
  vm.runInNewContext(fs.readFileSync("custom_components/alarmdotcom/www/alarm-webrtc-card.js", "utf8"), context);
  const card = new Card();
  card.isConnected = true;
  return { card, timers, delays, clock, document, context, listeners };
}

test("rotation preserves the current stream and resumes the same video", () => {
  const { card, timers } = loadCard();
  let played = 0;
  const video = { srcObject: {}, paused: true, play: () => { played++; return Promise.resolve(); } };
  card.querySelector = () => video;
  card.pc = { close: () => assert.fail("rotation must not close the peer") };
  card.disconnectedCallback();
  assert.equal(timers.size, 1);
  card.connectedCallback();
  assert.equal(timers.size, 0);
  assert.equal(played, 1);
});

test("actual card removal closes transports and invalidates outstanding credentials", () => {
  const { card, timers } = loadCard();
  let closed = 0;
  card.pc = { close: () => { closed++; } };
  card.ws = { close: () => { closed++; } };
  card._secureConfig = { private: "token" };
  card.isConnected = false;
  card.disconnectedCallback();
  [...timers.values()][0]();
  assert.equal(closed, 2);
  assert.equal(card._secureConfig, null);
  assert.equal(card._requestSerial, 1);
});

test("fullscreen uses standard API and falls back to the iPhone player", async () => {
  const { card, document } = loadCard();
  let entered = 0;
  card.querySelector = (name) => name === "ha-card" ? { requestFullscreen: async () => { entered++; } } : {};
  await card._toggleFullscreen();
  assert.equal(entered, 1);
  let exited = 0;
  document.fullscreenElement = {};
  document.exitFullscreen = async () => { exited++; };
  await card._toggleFullscreen();
  assert.equal(exited, 1);
  document.fullscreenElement = null;
  card.querySelector = (name) => name === "video" ? { webkitEnterFullscreen: () => { entered++; } } : {};
  await card._toggleFullscreen();
  assert.equal(entered, 2);
});

test("Janus websocket opening resolves after an open event", async () => {
  const { card, context } = loadCard();
  let socket;
  context.WebSocket = class { constructor() { socket = this; } close() {} };
  const connection = card._connectJanusWebSocket("wss://example.test");
  socket.onopen();
  assert.equal(await connection, socket);
});

test("late Janus connection cannot replace the current stream", async () => {
  const { card, context } = loadCard();
  context.RTCPeerConnection = class {};
  card.querySelector = () => ({});
  let resolveSocket;
  card._openJanusWebSocket = () => new Promise((resolve) => { resolveSocket = resolve; });
  const opening = card._startJanus({});
  card._streamGeneration++;
  let closed = false;
  resolveSocket({ close: () => { closed = true; } });
  await opening;
  assert.equal(closed, true);
  assert.equal(card.ws, null);
});


test("legacy token rejection closes transports and retries with newly requested credentials", async () => {
  const { card, context, timers } = loadCard();
  let closed = 0;
  context.RTCPeerConnection = class { close() { closed++; } };
  let socket;
  context.WebSocket = class { constructor() { socket = this; } close() { closed++; } };
  card.querySelector = () => ({});
  card.renderPlaceholder = () => {};
  card.config = { entity: "camera.test" };
  const oldConfig = { signallingServerUrl: "wss://example.test", signallingServerToken: "old", cameraAuthToken: "old" };
  card._secureConfig = oldConfig;
  card._currentConfig = oldConfig;
  card._connecting = true;
  await card._startLegacy(oldConfig);
  const lateMessage = socket.onmessage;
  await socket.onmessage({ data: JSON.stringify({ error: "Invalid token!" }) });
  assert.equal(closed, 2);
  assert.equal(card._secureConfig, null);
  assert.equal(card._currentConfig, null);
  assert.equal(card._connecting, false);
  assert.equal(timers.size, 1);
  // A queued close/error from the old stream must not consume another retry.
  await lateMessage({ data: JSON.stringify({ error: "Invalid token!" }) });
  assert.equal(card._retryCount, 1);
  let requested = 0;
  card._requestTokens = () => { requested++; };
  [...timers.values()][0]();
  assert.equal(requested, 1);
});

test("identical refreshed configuration can restart a closed stream", () => {
  const { card } = loadCard();
  const config = { signallingServerUrl: "wss://example.test", signallingServerToken: "same", cameraAuthToken: "same" };
  card.config = { entity: "camera.test" };
  card._secureConfig = config;
  card._currentConfig = config;
  card.renderVideo = () => {};
  let started = 0;
  card.startStream = () => { started++; };
  card.hass = { states: { "camera.test": {} } };
  assert.equal(started, 1);
});

test("dashboard return requests credentials and ignores the removed card's pending response", async () => {
  const { card, timers } = loadCard();
  card.config = { entity: "camera.test" };
  card.renderPlaceholder = () => {};
  card.querySelector = () => null;
  let resolveOld;
  let calls = 0;
  const hass = { states: { "camera.test": {} }, connection: { sendMessagePromise: () => {
    calls++;
    return new Promise((resolve) => { resolveOld = resolve; });
  } } };
  card.hass = hass;
  const staleResolve = resolveOld;
  card.isConnected = false;
  card.disconnectedCallback();
  timers.get(card._disconnectGrace)();
  // HA state updates while absent must not start new sessions.
  card.hass = hass;
  assert.equal(calls, 1);
  card.isConnected = true;
  card.connectedCallback();
  assert.equal(calls, 2);
  staleResolve({ signallingServerUrl: "wss://example.test", signallingServerToken: "stale", cameraAuthToken: "stale" });
  await Promise.resolve();
  assert.equal(card._secureConfig, null);
  assert.equal(card._requesting, true);
});

test("retry budget survives state updates and stops repeated token failures", () => {
  const { card, timers } = loadCard();
  card.config = { entity: "camera.test" };
  card.renderPlaceholder = () => {};
  let exhausted = 0;
  card._showReconnectButton = () => { exhausted++; };
  card._retryCount = card._maxRetries;
  card._scheduleRetry("Signaling rejected session");
  card._hass = { states: { "camera.test": {} }, connection: { sendMessagePromise: () => assert.fail("retry budget exhausted") } };
  card.hass = card._hass;
  assert.equal(exhausted, 1);
  assert.equal(timers.size, 0);
});


test("Janus rejection also discards credentials before retrying", async () => {
  const { card, context, timers } = loadCard();
  context.RTCPeerConnection = class { close() {} };
  context.WebSocket = { OPEN: 1 };
  const socket = { readyState: 1, send() {}, close() {} };
  card._openJanusWebSocket = async () => socket;
  card.querySelector = () => ({});
  card.renderPlaceholder = () => {};
  card._secureConfig = { janusToken: "synthetic-old" };
  await card._startJanus(card._secureConfig);
  await socket.onmessage({ data: JSON.stringify({ janus: "error", error: { code: 403, reason: "synthetic" } }) });
  assert.equal(card._secureConfig, null);
  assert.equal(card.ws, null);
  assert.equal(card.pc, null);
  assert.equal(timers.size, 1);
});

test("brief connections cannot renew the retry budget indefinitely", () => {
  const { card, timers } = loadCard();
  card.config = { entity: "camera.test" };
  card.renderPlaceholder = () => {};
  let exhausted = 0;
  card._showReconnectButton = () => { exhausted++; };
  for (let attempt = 0; attempt < 6; attempt++) {
    card.pc = { iceConnectionState: "connected", close() {} };
    card._markConnected();
    card._scheduleRetry("Stream ended");
    if (card._retryTimer) {
      clearTimeout(card._retryTimer);
      timers.delete(card._retryTimer);
      card._retryTimer = null;
    }
  }
  assert.equal(card._retryCount, 5);
  assert.equal(exhausted, 1);
  assert.equal(card._stableTimer, null);
});

test("retry count resets only after a stable live connection", async () => {
  const { card, timers, clock } = loadCard();
  const video = { currentTime: 0, paused: false };
  card.querySelector = () => video;
  card._startLegacy = async () => {};
  await card.startStream({});
  card._retryCount = 3;
  card.pc = { iceConnectionState: "connected", close() {} };
  card._markConnected();
  assert.equal(card._retryCount, 3);
  for (let i = 0; i < 6; i++) {
    clock.now += 5000;
    video.currentTime += 5;
    timers.get(card._mediaTimer)();
  }
  timers.get(card._stableTimer)();
  assert.equal(card._retryCount, 0);
  card._teardownStream();
});

test("late stability callback cannot reset a replacement stream's budget", () => {
  const { card, timers } = loadCard();
  card._retryCount = 3;
  card.pc = { iceConnectionState: "connected", close() {} };
  card._markConnected();
  const stale = timers.get(card._stableTimer);
  card._teardownStream();
  card._retryCount = 4;
  stale();
  assert.equal(card._retryCount, 4);
});

test("frequent recoveries have a rolling cap even after stable periods", () => {
  const { card, timers } = loadCard();
  card.renderPlaceholder = () => {};
  let exhausted = 0;
  card._showReconnectButton = () => { exhausted++; };
  for (let attempt = 0; attempt < 11; attempt++) {
    card._retryCount = 0; // Simulate each connection surviving the stability period.
    card._scheduleRetry("Stream ended");
    if (card._retryTimer) {
      timers.delete(card._retryTimer);
      card._retryTimer = null;
    }
  }
  assert.equal(card._retryWindow.length, 10);
  assert.equal(exhausted, 1);
});

test("brief dashboard reparenting cannot reset an exhausted retry budget", () => {
  const { card } = loadCard();
  card.querySelector = () => null;
  card._retryCount = 5;
  card.disconnectedCallback();
  card.connectedCallback();
  assert.equal(card._retryCount, 5);
});


test("Janus candidates arriving before the offer are retained and applied after it", async () => {
  const { card } = loadCard();
  const events = [];
  const pc = { remoteDescription: null,
    setRemoteDescription: async function(description) { this.remoteDescription = description; events.push("offer"); },
    addIceCandidate: async function(candidate) { assert.ok(this.remoteDescription); events.push(candidate); },
  };
  card.pc = pc;
  const generation = card._streamGeneration;
  const candidate = { candidate: "candidate:fixture", sdpMid: "v", sdpMLineIndex: 0 };
  await card._addRemoteCandidate(pc, candidate, generation);
  assert.equal(events.length, 0);
  await card._setRemoteDescription(pc, { type: "offer", sdp: "fixture" }, generation);
  assert.equal(events[0], "offer");
  assert.equal(events[1], candidate);
  assert.equal(card._remoteCandidates.has(pc), false);
});

test("Janus completion markers become browser end-of-candidates after the offer", async () => {
  const { card } = loadCard();
  const received = [];
  const pc = { remoteDescription: null,
    setRemoteDescription: async function(value) { this.remoteDescription = value; },
    addIceCandidate: async (candidate) => received.push(candidate),
  };
  card.pc = pc;
  await card._addRemoteCandidate(pc, { completed: true }, card._streamGeneration);
  await card._setRemoteDescription(pc, { type: "offer", sdp: "fixture" }, card._streamGeneration);
  assert.deepEqual(received, [null]);
});

test("remote candidates from a replaced stream cannot reach its replacement", async () => {
  const { card } = loadCard();
  const oldPc = { remoteDescription: {}, addIceCandidate: () => assert.fail("stale candidate applied") };
  const oldGeneration = card._streamGeneration;
  card._streamGeneration++;
  card.pc = {};
  await card._addRemoteCandidate(oldPc, { candidate: "stale" }, oldGeneration);
});

test("a rejected queued candidate does not discard the remaining candidates", async () => {
  const { card } = loadCard();
  const received = [];
  const pc = { remoteDescription: null,
    setRemoteDescription: async function(value) { this.remoteDescription = value; },
    addIceCandidate: async (candidate) => { if (candidate.bad) throw new Error("fixture"); received.push(candidate); },
  };
  card.pc = pc;
  await card._addRemoteCandidate(pc, { bad: true }, card._streamGeneration);
  const good = { candidate: "valid" };
  await card._addRemoteCandidate(pc, good, card._streamGeneration);
  await card._setRemoteDescription(pc, { type: "offer", sdp: "fixture" }, card._streamGeneration);
  assert.equal(received[0], good);
});

test("manual and bundled camera cards ship the same retry behavior", () => {
  assert.equal(
    fs.readFileSync("www/alarm-webrtc-card.js", "utf8"),
    fs.readFileSync("custom_components/alarmdotcom/www/alarm-webrtc-card.js", "utf8"),
  );
});


for (const transport of ["legacy", "janus"]) {
  test(`${transport} connected but frozen video requests a fresh bounded session`, async () => {
    const { card, timers, clock } = loadCard();
    const video = { currentTime: 1, paused: false };
    card.querySelector = () => video;
    card._startLegacy = card._startJanus = async () => {};
    let retries = [];
    card._scheduleRetry = (reason) => retries.push(reason);
    await card.startStream({ streamType: transport });
    card._connected = true;
    clock.now += 35000;
    timers.get(card._mediaTimer)();
    assert.deepEqual(retries, ["Video stalled"]);
  });
}

test("signaling open without media has a bounded startup deadline", async () => {
  const { card, timers, clock } = loadCard();
  card.querySelector = () => ({ currentTime: 0, paused: true });
  card._startLegacy = async () => {};
  let reason;
  card._scheduleRetry = (value) => { reason = value; };
  await card.startStream({});
  clock.now += 35000;
  timers.get(card._mediaTimer)();
  assert.equal(reason, "Stream startup timeout");
});

test("advancing decoded frames keep a healthy long-running stream open", async () => {
  const { card, timers, clock } = loadCard();
  let frames = 0;
  card.querySelector = () => ({ paused: false, getVideoPlaybackQuality: () => ({ totalVideoFrames: frames }) });
  card._startLegacy = async () => {};
  card._scheduleRetry = () => assert.fail("healthy media must not reconnect");
  await card.startStream({});
  card._connected = true;
  for (let i = 0; i < 120; i++) {
    clock.now += 5000;
    frames++;
    timers.get(card._mediaTimer)();
  }
});

test("background tabs and paused video do not consume the media retry budget", async () => {
  const { card, timers, clock, document } = loadCard();
  const video = { currentTime: 1, paused: false };
  card.querySelector = () => video;
  card._startLegacy = async () => {};
  card._scheduleRetry = () => assert.fail("suspended rendering is not transport failure");
  await card.startStream({});
  card._connected = true;
  document.hidden = true;
  clock.now += 100000;
  timers.get(card._mediaTimer)();
  document.hidden = false;
  clock.now += 100000;
  timers.get(card._mediaTimer)();
  video.paused = true;
  clock.now += 100000;
  timers.get(card._mediaTimer)();
});

test("teardown cancels media monitoring and old callbacks cannot retry a replacement", async () => {
  const { card, timers, clock } = loadCard();
  card.querySelector = () => ({ currentTime: 1, paused: false });
  card._startLegacy = async () => {};
  card._scheduleRetry = () => assert.fail("retired stream must stay retired");
  await card.startStream({});
  const id = card._mediaTimer;
  const stale = timers.get(id);
  card._teardownStream();
  assert.equal(timers.has(id), false);
  clock.now += 100000;
  stale();
});


test("frozen media closes old transports and requests new credentials through bounded retry", async () => {
  const { card, timers, clock } = loadCard();
  card.config = { entity: "camera.synthetic" };
  card._secureConfig = { private: "old-secret" };
  card.querySelector = () => ({ currentTime: 1, paused: false });
  card.renderPlaceholder = () => {};
  card._startLegacy = async () => {};
  let closed = 0;
  let requested = 0;
  card._hass = { connection: { sendMessagePromise: () => { requested++; return new Promise(() => {}); } } };
  await card.startStream({});
  card.pc = { close: () => { closed++; } };
  card.ws = { close: () => { closed++; } };
  card._connected = true;
  clock.now += 35000;
  timers.get(card._mediaTimer)();
  assert.equal(closed, 2);
  assert.equal(card._secureConfig, null);
  assert.equal(card._retryCount, 1);
  assert.equal(card._mediaTimer, null);
  timers.get(card._retryTimer)();
  assert.equal(requested, 1);
});

for (const transport of ["legacy", "janus"]) {
  test(`${transport} SDP rejection is consumed privately and retires the session`, async () => {
    const { card, context } = loadCard();
    let ws;
    context.WebSocket = class {
      static OPEN = 1;
      constructor() { ws = this; this.readyState = 1; }
      close() {}
      send() {}
    };
    context.RTCPeerConnection = class {
      async setRemoteDescription(description) { this.remoteDescription = description; }
      async createAnswer() { throw new Error("synthetic-secret-sdp"); }
      close() {}
    };
    card.querySelector = () => ({});
    card._isAppleClient = () => false;
    const messages = [];
    context.console = { debug: (...args) => messages.push(args.join(" ")) };
    card.config = { debug: true };
    card.renderPlaceholder = () => {};
    if (transport === "janus") {
      card._openJanusWebSocket = async () => new context.WebSocket();
      await card._startJanus({});
    } else {
      await card._startLegacy({});
    }
    const description = { type: "offer", sdp: "synthetic-secret-sdp" };
    await ws.onmessage({ data: JSON.stringify(transport === "janus" ? { jsep: description } : { sdp: description }) });
    assert.equal(card.pc, null);
    assert.equal(card.ws, null);
    assert.equal(card._retryCount, 1);
    assert(!messages.join(" ").includes("synthetic-secret-sdp"));
  });
}


test("teardown releases displayed remote tracks and the video attachment", () => {
  const { card } = loadCard();
  let stopped = 0;
  let paused = 0;
  const video = { srcObject: { getTracks: () => [{ stop: () => { stopped++; } }] }, pause: () => { paused++; } };
  card.querySelector = () => video;
  card._teardownStream();
  assert.equal(stopped, 1);
  assert.equal(paused, 1);
  assert.equal(video.srcObject, null);
});

test("teardown cancels a Janus socket before it opens and clears its timeout", async () => {
  const { card, context, timers } = loadCard();
  let socket;
  let closed = 0;
  context.WebSocket = class { constructor() { socket = this; } close() { closed++; } };
  const opening = card._connectJanusWebSocket("wss://synthetic.test");
  const rejected = assert.rejects(opening);
  card._teardownStream();
  await rejected;
  assert.equal(closed, 1);
  assert.equal(timers.size, 0);
  assert.equal(socket.onopen, null);
});

test("successful Janus opening clears its establishment timeout", async () => {
  const { card, context, timers } = loadCard();
  let socket;
  context.WebSocket = class { constructor() { socket = this; } close() {} };
  const opening = card._connectJanusWebSocket("wss://synthetic.test");
  socket.onopen();
  await opening;
  assert.equal(timers.size, 0);
});

test("a hidden tab that resumes between timer samples gets a fresh observation window", async () => {
  const { card, timers, clock, document, listeners } = loadCard();
  card.querySelector = () => ({ currentTime: 1, paused: false });
  card._startLegacy = async () => {};
  card._scheduleRetry = () => assert.fail("tab resume must not immediately retry");
  await card.startStream({});
  card._connected = true;
  document.hidden = true;
  listeners.get("visibilitychange")();
  clock.now += 100000;
  document.hidden = false;
  listeners.get("visibilitychange")();
  timers.get(card._mediaTimer)();
  card._teardownStream();
  assert.equal(listeners.size, 0);
});

test("a peer without media progress cannot reset its retry budget", () => {
  const { card, timers } = loadCard();
  card.pc = { iceConnectionState: "connected", close() {} };
  card._retryCount = 3;
  card._markConnected();
  timers.get(card._stableTimer)();
  assert.equal(card._retryCount, 3);
});


for (const outcome of ["teardown", "timeout", "complete"]) {
  test(`legacy ICE gathering ${outcome} releases its listener and timer`, async () => {
    const { card, context, timers } = loadCard();
    const listeners = new Map();
    let peer;
    let socket;
    const sent = [];
    context.RTCPeerConnection = class {
      constructor() { peer = this; this.iceGatheringState = "gathering"; }
      async setRemoteDescription(description) { this.remoteDescription = description; }
      async createAnswer() { return { type: "answer", sdp: "synthetic" }; }
      async setLocalDescription(answer) { this.localDescription = answer; }
      addEventListener(name, fn) { listeners.set(name, fn); }
      removeEventListener(name, fn) { if (listeners.get(name) === fn) listeners.delete(name); }
      close() {}
    };
    context.WebSocket = class { constructor() { socket = this; } send(value) { sent.push(value); } close() {} };
    card.querySelector = () => ({});
    card._isAppleClient = () => false;
    await card._startLegacy({});
    const handling = socket.onmessage({ data: JSON.stringify({ sdp: { type: "offer", sdp: "synthetic" } }) });
    for (let i = 0; i < 20 && !listeners.size; i++) await Promise.resolve();
    assert.equal(listeners.size, 1);
    if (outcome === "teardown") card._teardownStream();
    else if (outcome === "timeout") [...timers.values()][0]();
    else { peer.iceGatheringState = "complete"; listeners.get("icegatheringstatechange")(); }
    await handling;
    assert.equal(listeners.size, 0);
    assert.equal(timers.size, 0);
    assert.equal(card._cancelIceGather, null);
    assert.equal(sent.length, outcome === "teardown" ? 0 : 1);
  });
}


function diagnosticFixture() {
  const result = loadCard();
  const records = [];
  result.context.console = { debug: (...args) => records.push(args) };
  result.card.config = { debug: true };
  result.card._entityId = "camera.synthetic-private-value";
  return { ...result, records };
}

function syntheticStats(bytes, decoded) {
  return new Map([
    ["private-video-transport", { id: "private-video-transport", type: "transport", selectedCandidatePairId: "private-video-pair" }],
    ["private-audio-transport", { id: "private-audio-transport", type: "transport", selectedCandidatePairId: "private-audio-pair" }],
    ["private-video-pair", { type: "candidate-pair", localCandidateId: "private-local", remoteCandidateId: "private-remote" }],
    ["private-audio-pair", { type: "candidate-pair", localCandidateId: "private-audio-local" }],
    ["private-local", { candidateType: "relay", relayProtocol: "tls", address: "synthetic-private-value", url: "turn:synthetic-private-value", username: "synthetic-private-value", credential: "synthetic-private-value" }],
    ["private-remote", { candidateType: "srflx", ip: "synthetic-private-value" }],
    ["private-audio-local", { candidateType: "host" }],
    ["private-video", { id: "private-video", type: "inbound-rtp", kind: "video", transportId: "private-video-transport", bytesReceived: bytes, framesReceived: 20, framesDecoded: decoded, packetsLost: 0, ssrc: "synthetic-private-value", codecId: "synthetic-private-value" }],
    ["private-audio", { type: "inbound-rtp", kind: "audio", bytesReceived: 99999999, framesDecoded: 99999999 }],
  ]);
}

test("diagnostics identify the selected video TURN relay and receive/decode deltas without private stats", async () => {
  const { card, records, clock } = diagnosticFixture();
  let bytes = 100, decoded = 10;
  const peer = { iceConnectionState: "connected", connectionState: "connected", getStats: async () => syntheticStats(bytes, decoded) };
  card.pc = peer;
  await card._sampleDiagnostics(peer, card._streamGeneration, { media_progress: "advancing", stalled_ms: 0 });
  let sample = JSON.parse(records.at(-1)[1]);
  assert.equal(sample.stats_sample, "baseline");
  assert.equal(sample.local_candidate, "relay");
  assert.equal(sample.remote_candidate, "srflx");
  assert.equal(sample.relay_protocol, "tls");
  bytes = 200;
  clock.now += 5000;
  await card._sampleDiagnostics(peer, card._streamGeneration, { media_progress: "stalled", stalled_ms: 5000 });
  sample = JSON.parse(records.at(-1)[1]);
  assert.equal(sample.bytes_received_delta, 100);
  assert.equal(sample.sample_interval_ms, 5000);
  assert.equal(sample.frames_decoded_delta, 0);
  assert.equal(sample.frames_received_delta, 0);
  assert.equal(sample.media_progress, "stalled");
  assert.equal(sample.ice_state, "connected");
  bytes = 1; decoded = 1;
  await card._sampleDiagnostics(peer, card._streamGeneration, {});
  sample = JSON.parse(records.at(-1)[1]);
  assert.equal(sample.stats_sample, "counter_reset");
  assert.equal(sample.bytes_received_delta, undefined);
  assert(!JSON.stringify(records).includes("synthetic-private-value"));
  assert(!JSON.stringify(records).includes("private-video"));
});

test("diagnostic output is strictly allowlisted including malformed state and numeric fields", () => {
  const { card, records } = diagnosticFixture();
  const secret = "synthetic-private-value";
  card._diagnostic("ice_state", { ice_state: secret, connection_state: { private: secret }, error_code: secret, frames_decoded_delta: NaN, url: secret, token: secret, headers: secret });
  const sample = JSON.parse(records[0][1]);
  assert.deepEqual(sample, { event: "ice_state", card: 1, stream: 0, ice_state: "unknown", connection_state: "unknown" });
  card._diagnostic(secret, { token: secret });
  card._log("Safe event", { token: secret });
  assert.equal(records.length, 2);
  assert(!JSON.stringify(records).includes(secret));
});

test("debug disabled performs no stats collection or diagnostic logging", async () => {
  const { card, records } = diagnosticFixture();
  card.config.debug = false;
  const peer = { getStats: () => assert.fail("opt-in only") };
  card.pc = peer;
  await card._sampleDiagnostics(peer, card._streamGeneration, {});
  card._diagnostic("media_stall", { stalled_ms: 30000 });
  assert.equal(records.length, 0);
});

test("late stats are discarded and a pending request cannot accumulate more requests", async () => {
  const { card, records } = diagnosticFixture();
  let resolve;
  let calls = 0;
  const peer = { getStats: () => { calls++; return new Promise((done) => { resolve = done; }); } };
  card.pc = peer;
  const sampling = card._sampleDiagnostics(peer, card._streamGeneration, {});
  await card._sampleDiagnostics(peer, card._streamGeneration, {});
  assert.equal(calls, 1);
  card._streamGeneration++;
  card.pc = {};
  resolve(syntheticStats(100, 10));
  await sampling;
  assert.equal(records.length, 0);
  assert.equal(card._diagnosticPending.has(peer), false);
});

test("unsupported stats and private stats errors do not interrupt playback", async () => {
  const { card, records } = diagnosticFixture();
  const peer = { getStats: async () => { throw new Error("synthetic-private-value"); } };
  card.pc = peer;
  await card._sampleDiagnostics(peer, card._streamGeneration, {});
  assert.equal(JSON.parse(records[0][1]).event, "stats_unavailable");
  assert(!JSON.stringify(records).includes("synthetic-private-value"));
});

for (const transport of ["legacy", "janus"]) {
  test(`${transport} ICE events log only safe states/codes and handlers are released`, async () => {
    const { card, records, context } = diagnosticFixture();
    context.RTCPeerConnection = class { close() {} };
    context.WebSocket = class { static OPEN = 1; constructor() { this.readyState = 1; } send() {} close() {} };
    card.querySelector = () => ({});
    card._openJanusWebSocket = async () => new context.WebSocket();
    if (transport === "legacy") await card._startLegacy({}); else await card._startJanus({});
    const peer = card.pc;
    peer.iceConnectionState = "connected";
    peer.connectionState = "connected";
    peer.oniceconnectionstatechange();
    peer.onicecandidateerror({ errorCode: 701, url: "turn:synthetic-private-value", address: "synthetic-private-value", errorText: "synthetic-private-value" });
    const stale = peer.onicecandidateerror;
    assert(records.some((args) => args[0] === "[AlarmWebRTC diagnostics]" && JSON.parse(args[1]).error_code === 701));
    assert(!JSON.stringify(records).includes("synthetic-private-value"));
    card._teardownStream();
    assert.equal(peer.onicecandidateerror, null);
    assert.equal(peer.onconnectionstatechange, null);
    const count = records.length;
    stale({ errorCode: 701 });
    assert.equal(records.length, count);
  });
}

test("media stall diagnostic survives teardown and contains no media or credentials", async () => {
  const { card, records, timers, clock } = diagnosticFixture();
  const video = { currentTime: 0, paused: false };
  card.querySelector = () => video;
  card._startLegacy = async () => {};
  card._scheduleRetry = () => card._teardownStream();
  await card.startStream({});
  card._connected = true;
  clock.now += 35000;
  timers.get(card._mediaTimer)();
  const sample = records.filter((args) => args[0] === "[AlarmWebRTC diagnostics]").map((args) => JSON.parse(args[1])).find((entry) => entry.event === "media_stall");
  assert.equal(sample.stalled_ms, 35000);
  assert.equal(sample.media_progress, "stalled");
  assert.equal(card._mediaTimer, null);
});


test("ambiguous selected transports and missing counters are reported as unknown rather than guessed", async () => {
  const { card, records } = diagnosticFixture();
  const stats = syntheticStats(100, 10);
  stats.delete("private-video");
  stats.delete("private-audio");
  const peer = { getStats: async () => stats };
  card.pc = peer;
  await card._sampleDiagnostics(peer, card._streamGeneration, {});
  const sample = JSON.parse(records[0][1]);
  assert.equal(sample.local_candidate, "unknown");
  assert.equal(sample.stats_sample, "unavailable");
  assert.equal(sample.bytes_received_delta, undefined);
});


test("anonymous card and stream counters distinguish simultaneous sessions without entity IDs", () => {
  const { card, context, records } = diagnosticFixture();
  const other = new card.constructor();
  other.config = { debug: true };
  other._entityId = "camera.synthetic-private-value";
  card._diagnostic("ice_state", { ice_state: "connected" });
  other._diagnostic("ice_state", { ice_state: "connected" });
  card._streamGeneration++;
  card._diagnostic("ice_state", { ice_state: "checking" });
  const samples = records.map((args) => JSON.parse(args[1]));
  assert.notEqual(samples[0].card, samples[1].card);
  assert.equal(samples[0].card, samples[2].card);
  assert.notEqual(samples[0].stream, samples[2].stream);
  assert(!JSON.stringify(records).includes("synthetic-private-value"));
});

test("a replaced inbound RTP stream starts a new counter baseline even if its totals increased", async () => {
  const { card, records } = diagnosticFixture();
  let stats = syntheticStats(100, 10);
  const peer = { getStats: async () => stats };
  card.pc = peer;
  await card._sampleDiagnostics(peer, card._streamGeneration, {});
  stats = syntheticStats(1000, 100);
  stats.get("private-video").id = "synthetic-private-replacement";
  await card._sampleDiagnostics(peer, card._streamGeneration, {});
  let sample = JSON.parse(records.at(-1)[1]);
  assert.equal(sample.stats_sample, "stream_changed");
  assert.equal(sample.bytes_received_delta, undefined);
  stats.get("private-video").bytesReceived = 1100;
  await card._sampleDiagnostics(peer, card._streamGeneration, {});
  sample = JSON.parse(records.at(-1)[1]);
  assert.equal(sample.bytes_received_delta, 100);
  assert(!JSON.stringify(records).includes("synthetic-private-replacement"));
});

test("unidentified inbound RTP streams cannot produce misleading cumulative deltas", async () => {
  const { card, records } = diagnosticFixture();
  const stats = syntheticStats(100, 10);
  delete stats.get("private-video").id;
  const peer = { getStats: async () => stats };
  card.pc = peer;
  await card._sampleDiagnostics(peer, card._streamGeneration, {});
  stats.get("private-video").bytesReceived = 900;
  await card._sampleDiagnostics(peer, card._streamGeneration, {});
  const sample = JSON.parse(records.at(-1)[1]);
  assert.equal(sample.stats_sample, "stream_changed");
  assert.equal(sample.bytes_received_delta, undefined);
});


test("changing counter availability establishes a baseline instead of pretending video advanced", async () => {
  const { card, records } = diagnosticFixture();
  const stats = syntheticStats(100, 10);
  stats.set("private-second", { id: "private-second", type: "inbound-rtp", kind: "video", transportId: "private-video-transport", bytesReceived: 100 });
  const peer = { getStats: async () => stats };
  card.pc = peer;
  await card._sampleDiagnostics(peer, card._streamGeneration, {});
  stats.get("private-second").framesDecoded = 100;
  await card._sampleDiagnostics(peer, card._streamGeneration, {});
  const sample = JSON.parse(records.at(-1)[1]);
  assert.equal(sample.stats_sample, "baseline");
  assert.equal(sample.frames_decoded_delta, undefined);
});

test("changing camera entities retires the old media and fetches the new entity's credentials", () => {
  const { card, timers } = loadCard();
  card.config = { entity: "camera.old" };
  card._secureConfig = { signallingServerUrl: "wss://same.example.test", cameraAuthToken: "old" };
  card._connected = true;
  card._requesting = true;
  card._retryCount = 5;
  let closed = 0, stopped = 0;
  card.pc = { close: () => { closed++; } };
  card.ws = { close: () => { closed++; } };
  const video = { srcObject: { getTracks: () => [{ stop: () => { stopped++; } }] } };
  card.querySelector = () => video;
  card.renderPlaceholder = () => {};
  card.setConfig({ entity: "camera.new" });
  assert.equal(closed, 2);
  assert.equal(stopped, 1);
  assert.equal(card._secureConfig, null);
  assert.equal(card._retryCount, 0);
  assert.equal(card._requesting, false);
  let requested;
  card.hass = { states: { "camera.new": {} }, connection: { sendMessagePromise: (request) => { requested = request; return new Promise(() => {}); } } };
  assert.equal(requested.entity_id, "camera.new");
});

test("same-camera configuration updates preserve the current media", () => {
  const { card } = loadCard();
  card.config = { entity: "camera.same" };
  card._connected = true;
  card.pc = { close: () => assert.fail("same camera must keep streaming") };
  card.setConfig({ entity: "camera.same", debug: true });
  assert.equal(card._connected, true);
});


test("malformed diagnostic numbers are rejected without coercion or private exceptions", () => {
  const { card, records } = diagnosticFixture();
  card._diagnostic("ice_candidate_error", { error_code: { valueOf: () => { throw new Error("synthetic-private-value"); } } });
  const sample = JSON.parse(records.at(-1)[1]);
  assert.equal(sample.error_code, undefined);
  assert(!JSON.stringify(records).includes("synthetic-private-value"));
});


async function playingTransport(transport) {
  const env = loadCard();
  const { card, context } = env;
  const counters = { closed: 0, stopped: 0, frames: 10 };
  context.RTCPeerConnection = class {
    constructor() { this.iceConnectionState = "connected"; this.connectionState = "connected"; }
    close() { counters.closed++; }
  };
  context.WebSocket = class { static OPEN = 1; constructor() { this.readyState = 1; } send() {} close() {} };
  const stream = { getTracks: () => [{ stop: () => { counters.stopped++; } }] };
  const video = { paused: false, srcObject: null, getVideoPlaybackQuality: () => ({ totalVideoFrames: counters.frames }) };
  card.querySelector = () => video;
  card.renderPlaceholder = () => {};
  card._openJanusWebSocket = async () => new context.WebSocket();
  if (transport === "legacy") await card._startLegacy({}); else await card._startJanus({});
  card.pc.ontrack({ streams: [stream] });
  card._startMediaMonitor(card._streamGeneration);
  const tick = (moving) => {
    env.clock.now += 5000;
    if (moving) counters.frames++;
    env.timers.get(card._mediaTimer)();
  };
  tick(true);
  return { ...env, counters, video, stream, tick };
}


for (const transport of ["legacy", "janus"]) {
  test(`${transport} transient ICE disconnection leaves useful media running`, async () => {
    const { card, counters, video, stream, tick } = await playingTransport(transport);
    const pc = card.pc;
    pc.iceConnectionState = "disconnected";
    pc.oniceconnectionstatechange();
    tick(true);
    pc.iceConnectionState = "connected";
    pc.oniceconnectionstatechange();
    assert.equal(card.pc, pc);
    assert.equal(video.srcObject, stream);
    assert.equal(counters.closed, 0);
    assert.equal(counters.stopped, 0);
    assert.equal(card._retryCount, 0);
  });

  test(`${transport} ICE failure still recovers immediately with one retry`, async () => {
    const { card, counters } = await playingTransport(transport);
    const stale = card.ws.onclose;
    card.pc.iceConnectionState = "failed";
    card.pc.oniceconnectionstatechange();
    stale();
    assert.equal(card.pc, null);
    assert.equal(counters.closed, 1);
    assert.equal(counters.stopped, 1);
    assert.equal(card._retryCount, 1);
  });

  test(`${transport} aggregate failure alone cannot interrupt advancing video`, async () => {
    const { card, counters, video, stream, tick } = await playingTransport(transport);
    const pc = card.pc;
    pc.connectionState = "failed";
    pc.onconnectionstatechange();
    assert.equal(card.pc, pc, "recent decoded media must not be discarded on aggregate state alone");
    for (let i = 0; i < 12; i++) tick(true);
    assert.equal(card.pc, pc);
    assert.equal(video.srcObject, stream);
    assert.equal(counters.closed, 0);
    assert.equal(card._retryCount, 0);
  });

  test(`${transport} actual media loss after aggregate failure remains bounded`, async () => {
    const { card, counters, tick } = await playingTransport(transport);
    card.pc.connectionState = "failed";
    card.pc.onconnectionstatechange();
    for (let i = 0; i < 6; i++) tick(false);
    assert.equal(card.pc, null);
    assert.equal(counters.closed, 1);
    assert.equal(card._retryCount, 1);
  });

  test(`${transport} closed aggregate state is terminal and stale events cannot repeat cleanup`, async () => {
    const { card, counters } = await playingTransport(transport);
    const pc = card.pc;
    const stale = pc.onconnectionstatechange;
    pc.connectionState = "closed";
    stale();stale();
    assert.equal(card.pc, null);
    assert.equal(counters.closed, 1);
    assert.equal(card._retryCount, 1);
  });

  test(`${transport} real disconnected transport bounds recovery even without browser metrics`, async () => {
    const { card, counters, video, tick } = await playingTransport(transport);
    video.getVideoPlaybackQuality = () => { throw new Error("unsupported"); };
    card.pc.iceConnectionState = "disconnected";
    card.pc.oniceconnectionstatechange();
    for (let i = 0; i < 6; i++) tick(false);
    assert.equal(card.pc, null);
    assert.equal(counters.closed, 1);
    assert.equal(card._retryCount, 1);
  });

  test(`${transport} final removal releases active media, peers and timers`, async () => {
    const { card, counters, timers } = await playingTransport(transport);
    card.isConnected = false;
    card.disconnectedCallback();timers.get(card._disconnectGrace)();
    assert.equal(card.pc, null);
    assert.equal(card.ws, null);
    assert.equal(counters.closed, 1);
    assert.equal(counters.stopped, 1);
    assert.equal(card._mediaTimer, null);
    assert.equal(card._removeMediaMonitor, null);
    assert.equal(card._stableTimer, null);
  });
}

test("legacy signaling close keeps advancing media on the same peer", async () => {
  const { card, counters, video, stream, tick } = await playingTransport("legacy");
  const pc = card.pc;
  card.ws.onclose();
  assert.equal(card.pc, pc);
  for (let i = 0; i < 12; i++) tick(true);
  assert.equal(video.srcObject, stream);
  assert.equal(card.ws, null);
  assert.equal(counters.closed, 0);
  assert.equal(card._retryCount, 0);
});

test("legacy missing metrics and missing signaling do not prove stalled video", async () => {
  const { card, counters, video, tick } = await playingTransport("legacy");
  const pc = card.pc;
  card.ws.onclose();
  video.getVideoPlaybackQuality = () => { throw new Error("unsupported"); };
  for (let i = 0; i < 12; i++) tick(false);
  assert.equal(card.pc, pc);
  assert.equal(counters.closed, 0);
  assert.equal(card._retryCount, 0);
});

test("legacy observable media stalls after signaling loss still recover", async () => {
  const { card, counters, tick } = await playingTransport("legacy");
  card.ws.onclose();
  for (let i = 0; i < 6; i++) tick(false);
  assert.equal(card.pc, null);
  assert.equal(counters.closed, 1);
  assert.equal(card._retryCount, 1);
});

test("legacy late signaling work cannot interrupt retained video", async () => {
  const { card, counters } = await playingTransport("legacy");
  let reject;
  const queued = card._signalingHandler(card._streamGeneration, () => new Promise((_resolve, fail) => { reject = fail; }));
  const pending = queued({});card.ws.onclose();
  reject(new Error("synthetic-private-negotiation"));await pending;await queued({});
  assert.equal(counters.closed, 0);
  assert.equal(card._retryCount, 0);
});

test("Janus loss of control must not retain an unreclaimed orphan session", async () => {
  const { card, counters, context } = await playingTransport("janus");
  const cleared = [];
  context.clearInterval = (id) => cleared.push(id);
  card._janusKeepalive = 42;
  const stale = card.ws.onclose;
  stale();
  assert.equal(card.pc, null, "without reclaim the Janus session must recover through the bounded retry path");
  stale();
  assert.equal(card.ws, null);
  assert.equal(counters.closed, 1);
  assert.equal(counters.stopped, 1);
  assert.deepEqual(cleared, [42]);
  assert.equal(card._retryCount, 1);
});

test("Janus useful media and live control preserve the session keepalive", async () => {
  const { card, context, tick } = await playingTransport("janus");
  let keepalive;
  const sent = [];
  context.setInterval = (fn, delay) => { assert.equal(delay, 25000);keepalive = fn;return 42; };
  context.clearInterval = () => assert.fail("healthy control must retain its keepalive");
  card._janusKeepalive = card._startJanusKeepalive(card.ws, 7, (message) => sent.push(message));
  const peer = card.pc;
  peer.connectionState = "failed";peer.onconnectionstatechange();
  for (let i = 0; i < 12; i++) tick(true);
  keepalive();
  assert.equal(card.pc, peer);
  assert.equal(card._janusKeepalive, 42);
  assert.equal(sent[0].janus, "keepalive");
  assert.equal(sent[0].session_id, 7);
});


test("legacy repeated close callbacks cannot destroy retained media", async () => {
  const { card, counters } = await playingTransport("legacy");
  const pc = card.pc;
  const closed = card.ws.onclose;
  closed();closed();
  assert.equal(card.pc, pc);
  assert.equal(counters.closed, 0);
  assert.equal(card._retryCount, 0);
});


for (const transport of ["legacy", "janus"]) {
  for (const suspendedBy of ["hidden", "paused", "detached"]) {
    test(`${transport} aggregate failure respects ${suspendedBy} playback and recovers after resume`, async () => {
      const { card, counters, clock, document, video, tick, listeners } = await playingTransport(transport);
      const pc = card.pc;
      clock.now += 11000;
      if (suspendedBy === "hidden") document.hidden = true;
      if (suspendedBy === "paused") video.paused = true;
      if (suspendedBy === "detached") card.isConnected = false;
      pc.connectionState = "failed";
      pc.onconnectionstatechange();
      assert.equal(card.pc, pc, "suspended playback must not trigger a background restart");
      assert.equal(card._retryCount, 0);
      tick(false);
      document.hidden = false;video.paused = false;card.isConnected = true;
      if (suspendedBy === "hidden") listeners.get("visibilitychange")();
      tick(false); // Resume establishes a fresh watchdog observation window.
      for (let i = 0; i < 6; i++) tick(false);
      assert.equal(card.pc, null);
      assert.equal(counters.closed, 1);
      assert.equal(counters.stopped, 1);
      assert.equal(card._retryCount, 1);
    });
  }
}

for (const [hint, expected] of [[360, 360], [undefined, 900], [-5, 900], [901, 900], ["181", 900], [180, 180]]) {
  test("Janus respects camera limits with a 900s fallback " + String(hint), async () => {
    const { card, context, clock, timers } = loadCard();
    const sent = [], events = [];
    context.RTCPeerConnection = class { close() {} };
    context.WebSocket = { OPEN: 1 };
    context.console = { debug: (...args) => events.push(JSON.stringify(args)) };
    const socket = { readyState: 1, send(data) { sent.push(JSON.parse(data)); }, close() {} };
    card._openJanusWebSocket = async () => socket;
    card._startJanusKeepalive = () => 123;
    card.querySelector = () => ({});
    card.renderPlaceholder = () => {};
    card.config = { entity: "camera.example", debug: true };
    await card._startJanus({ janusToken: "private-token", proxyUrl: "private-media", proxyStreamTimeoutTime: hint });
    for (const id of [41, 42]) {
      await socket.onmessage({ data: JSON.stringify({ janus: "success", data: { id } }) });
    }
    assert.equal(sent.at(-1).body.timeout_seconds, expected);
    assert.equal(sent.at(-1).body.max_timeout_seconds, 900);
    clock.now += 185000;
    await socket.onmessage({ data: JSON.stringify({ janus: "timeout", reason: "private-error" }) });
    assert.equal(card.ws, null);
    assert.equal(timers.size, 1);
    assert.match(events.join(" "), /janus_proxy_end/);
    assert.match(events.join(" "), /185000/);
    assert.doesNotMatch(events.join(" "), /private-/);
  });
}

test("connected Janus timeout renews without collapsing the card", async () => {
  const { card, context } = loadCard();
  const video = { srcObject: { getTracks: () => [] }, paused: false, play: async () => {} };
  let requested = 0;
  let placeholder = 0;
  context.RTCPeerConnection = class { close() {} };
  context.WebSocket = { OPEN: 1 };
  const socket = { readyState: 1, send() {}, close() {} };
  card._openJanusWebSocket = async () => socket;
  card._startJanusKeepalive = () => 123;
  card.querySelector = (sel) => sel === "video" ? video : video;
  card.renderPlaceholder = () => { placeholder += 1; };
  card._requestTokens = () => { requested += 1; };
  card.config = { entity: "camera.example" };
  await card._startJanus({ janusToken: "private-token", proxyUrl: "private-media" });
  card._connected = true;
  await socket.onmessage({ data: JSON.stringify({ janus: "timeout" }) });
  assert.equal(requested, 1);
  assert.equal(placeholder, 0);
  assert.equal(card._keepViewRenewal, true);
  assert.equal(video.srcObject !== null, true);
  assert.equal(card._retryCount, 1);
  assert.equal(card._retryWindow.length, 1);
});

test("unconnected Janus timeout still uses the bounded reconnect path", async () => {
  const { card, context, timers } = loadCard();
  context.RTCPeerConnection = class { close() {} };
  context.WebSocket = { OPEN: 1 };
  const socket = { readyState: 1, send() {}, close() {} };
  card._openJanusWebSocket = async () => socket;
  card._startJanusKeepalive = () => 123;
  card.querySelector = () => ({});
  let placeholder = 0;
  card.renderPlaceholder = () => { placeholder += 1; };
  await card._startJanus({ janusToken: "private-token", proxyUrl: "private-media" });
  await socket.onmessage({ data: JSON.stringify({ janus: "timeout" }) });
  assert.equal(card._keepViewRenewal, false);
  assert.equal(card._retryCount, 1);
  assert.equal(placeholder, 1);
  assert.equal(timers.size, 1);
});

test("connected Janus keep-view renewals still honor the rolling retry cap", () => {
  const { card } = loadCard();
  const video = { srcObject: { getTracks: () => [] }, paused: false, play: async () => {} };
  card.querySelector = (sel) => sel === "video" ? video : video;
  card.renderPlaceholder = () => {};
  card._requestTokens = () => {};
  let exhausted = 0;
  card._showReconnectButton = () => { exhausted += 1; };
  for (let attempt = 0; attempt < 11; attempt++) {
    card._retryCount = 0;
    card._connected = true;
    card.pc = { close() {} };
    card.ws = { close() {} };
    card._renewConnectedJanus("Janus session timeout");
  }
  assert.equal(card._retryWindow.length, 10);
  assert.equal(exhausted, 1);
});
