/*
 * Earlier Alarm.com WebRTC card implementation: kjjohnsen
 * https://github.com/kjjohnsen/HomeAssistantADCCameraIntegration
 * First published there on February 14, 2026. The initial card added to this
 * project on March 20, 2026 shares this implementation's foundation.
 * Subsequent integration, security and playback changes are maintained here.
 * Retained upstream license notice for the shared portions follows.
 *
 * MIT License
 *
 * Copyright (c) 2026 kjjohnsen
 *
 * Permission is hereby granted, free of charge, to any person obtaining a copy
 * of this software and associated documentation files (the "Software"), to deal
 * in the Software without restriction, including without limitation the rights
 * to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 * copies of the Software, and to permit persons to whom the Software is
 * furnished to do so, subject to the following conditions:
 *
 * The above copyright notice and this permission notice shall be included in all
 * copies or substantial portions of the Software.
 *
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 * SOFTWARE.
 */

// Alarm.com WebRTC card: tokens are retrieved over authenticated HA websocket.

class AlarmWebRTCCard extends HTMLElement {
  static _diagnosticSerial = 0;

  constructor() {
    super();
    this._connected = false;
    this._connecting = false;
    this._requesting = false;
    this._currentConfig = null;
    this._secureConfig = null;
    this._requestSerial = 0;
    this._requestTimeout = null;
    this._retryTimer = null;
    this._retryCount = 0;
    this._maxRetries = 5;
    this._retryDelayMs = 4000;
    this._stableTimer = null;
    this._retryWindow = [];
    this._wasRemoved = false;
    this._remoteCandidates = new WeakMap();
    this.pc = null;
    this.ws = null;
    this.remoteId = null;
    this._janusKeepalive = null;
    this._entityId = null;
    this._disconnectGrace = null;
    this._streamGeneration = 0;
    this._mediaTimer = null;
    this._removeMediaMonitor = null;
    this._lastMediaProgress = null;
    this._cancelSocketOpen = null;
    this._cancelIceGather = null;
    this._diagnosticCard = ++AlarmWebRTCCard._diagnosticSerial;
    this._diagnosticStats = new WeakMap();
    this._diagnosticPending = new WeakSet();
    this._keepViewRenewal = false;
  }

  _log(...args) {
    // Never print stream configuration, tokens, or signaling payloads.
    if (this.config?.debug) console.debug("[AlarmWebRTC]", args.length ? String(args[0]) : "event");
  }

  _diagnostic(event, fields = {}) {
    if (!this.config?.debug || !["janus_proxy_create", "janus_proxy_end", "media_sample", "media_stall", "ice_state", "ice_candidate_error", "stats_unavailable"].includes(event)) return;
    // Explicit schema: never pass stats records, candidates, errors or arbitrary
    // strings to the console. Candidate IDs/addresses and credentials stay local.
    const safe = { event };
    if (Number.isSafeInteger(this._diagnosticCard) && this._diagnosticCard > 0) safe.card = this._diagnosticCard;
    if (Number.isSafeInteger(this._streamGeneration) && this._streamGeneration >= 0) safe.stream = this._streamGeneration;
    const enums = {
      proxy_end: ["hangup", "timeout", "detached", "error", "plugin_error", "socket_closed"],
      ice_state: ["new", "checking", "connected", "completed", "disconnected", "failed", "closed"],
      connection_state: ["new", "connecting", "connected", "disconnected", "failed", "closed"],
      local_candidate: ["host", "srflx", "prflx", "relay"],
      remote_candidate: ["host", "srflx", "prflx", "relay"],
      relay_protocol: ["udp", "tcp", "tls"],
      media_progress: ["advancing", "stalled", "suspended", "unavailable"],
      stats_sample: ["baseline", "delta", "counter_reset", "stream_changed", "unavailable"],
    };
    for (const [key, values] of Object.entries(enums)) {
      if (key in fields) safe[key] = values.includes(fields[key]) ? fields[key] : "unknown";
    }
    for (const key of ["proxy_timeout_s", "proxy_age_ms", "bytes_received_delta", "frames_received_delta", "frames_decoded_delta", "packets_lost_delta", "stalled_ms", "sample_interval_ms", "error_code"]) {
      const value = fields[key];
      if (!Number.isSafeInteger(value) || value < 0) continue;
      if (key === "error_code" && (value < 300 || value > 799)) continue;
      safe[key] = value;
    }
    console.debug("[AlarmWebRTC diagnostics]", JSON.stringify(safe));
  }

  async _sampleDiagnostics(pc, generation, media) {
    if (!this.config?.debug || !pc || typeof pc.getStats !== "function" || this._diagnosticPending.has(pc)) return;
    this._diagnosticPending.add(pc);
    try {
      const stats = await pc.getStats();
      if (generation !== this._streamGeneration || pc !== this.pc || !this.config?.debug) return;
      let pair;
      const transports = [];
      const videoTransports = new Set();
      const videoStreams = new Set();
      let streamIdentityKnown = true;
      const totals = {};
      const contributors = {};
      stats.forEach((record) => {
        if (record.type === "transport" && record.selectedCandidatePairId) transports.push(record);
        if (record.type !== "inbound-rtp" || record.isRemote || (record.kind !== "video" && record.mediaType !== "video")) return;
        if (typeof record.id === "string" && record.id) videoStreams.add(record.id);
        else streamIdentityKnown = false;
        if (record.transportId) videoTransports.add(record.transportId);
        for (const key of ["bytesReceived", "framesReceived", "framesDecoded", "packetsLost"]) {
          if (Number.isSafeInteger(record[key]) && record[key] >= 0) {
            totals[key] = (totals[key] || 0) + record[key];
            (contributors[key] ||= new Set()).add(record.id);
          }
        }
      });
      const pairIds = new Set(transports.filter((record) => !videoTransports.size || videoTransports.has(record.id)).map((record) => record.selectedCandidatePairId));
      if (pairIds.size === 1) pair = stats.get([...pairIds][0]);
      if (!videoTransports.size && !pairIds.size) {
        const selected = [];
        stats.forEach((record) => { if (record.type === "candidate-pair" && record.selected === true) selected.push(record); });
        if (selected.length === 1) pair = selected[0];
      }
      const local = pair ? stats.get(pair.localCandidateId) : null;
      const remote = pair ? stats.get(pair.remoteCandidateId) : null;
      const fields = { ...media, ice_state: pc.iceConnectionState, connection_state: pc.connectionState,
        local_candidate: local?.candidateType, remote_candidate: remote?.candidateType, relay_protocol: local?.relayProtocol };
      const sampledAt = performance.now();
      const previousSample = this._diagnosticStats.get(pc);
      const previous = previousSample?.totals;
      const streamsChanged = previousSample && (!streamIdentityKnown || !previousSample.streamIdentityKnown ||
        videoStreams.size !== previousSample.videoStreams.size || [...videoStreams].some((id) => !previousSample.videoStreams.has(id)));
      const countersChanged = previous && Object.keys({ ...previous, ...totals }).some((key) =>
        !contributors[key] || !previousSample.contributors[key] || contributors[key].size !== previousSample.contributors[key].size ||
        [...contributors[key]].some((id) => !previousSample.contributors[key].has(id)));
      if (previousSample) fields.sample_interval_ms = Math.max(0, Math.floor(sampledAt - previousSample.at));
      fields.stats_sample = !Object.keys(totals).length ? "unavailable" : !previous || !Object.keys(previous).length ? "baseline" : streamsChanged ? "stream_changed" : countersChanged ? "baseline" :
        Object.keys(totals).some((key) => Number.isSafeInteger(previous[key]) && totals[key] < previous[key]) ? "counter_reset" : "delta";
      for (const [key, name] of Object.entries({ bytesReceived: "bytes_received_delta", framesReceived: "frames_received_delta", framesDecoded: "frames_decoded_delta", packetsLost: "packets_lost_delta" })) {
        if (fields.stats_sample === "delta" && Number.isSafeInteger(totals[key]) && Number.isSafeInteger(previous[key]) && totals[key] >= previous[key]) fields[name] = totals[key] - previous[key];
      }
      this._diagnosticStats.set(pc, { totals, at: sampledAt, videoStreams, streamIdentityKnown, contributors });
      this._diagnostic("media_sample", fields);
    } catch {
      if (generation === this._streamGeneration && pc === this.pc) this._diagnostic("stats_unavailable");
    } finally {
      this._diagnosticPending.delete(pc);
    }
  }

  // Several Alarm.com camera models offer H.264 at a profile-level-id (e.g. 4d4028,
  // Main Profile Level 4.0) that iOS/Safari's hardware decoder either rejects outright
  // or accepts without ever actually rendering frames, producing a black video element
  // with no error anywhere in the pipeline. Chrome/Android are unaffected. Forcing the
  // offer to 42e01f (Constrained Baseline Profile, Level 3.1) is the profile most
  // consistently supported across Apple's decoders and resolves this for the majority
  // of camera models. See #38.
  //
  // Detection intentionally covers Safari on both iOS and macOS, not just iOS: some
  // users only saw the black screen on macOS Safari while Chrome on the same Mac worked
  // fine, so gating on iOS alone misses real cases.
  _isAppleClient() {
    const ua = navigator.userAgent.toLowerCase();
    const isIOS =
      /ipad|iphone|ipod/.test(ua) ||
      (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
    const isSafari = ua.includes("safari") && !ua.includes("chrome") && !ua.includes("chromium");
    const isMac = navigator.platform.toLowerCase().includes("mac");
    return isIOS || isSafari || isMac;
  }

  // Match any profile-level-id, not just the specific 4d4028 value one camera model was
  // observed sending. Different Alarm.com camera models encode at different profiles, and
  // matching only the literal value seen on one test camera silently does nothing for
  // every other model - matching the mixed results reported in #38, where the original
  // fix worked for some users' cameras but not others'.
  // Some models (ADC-V724x, ADC-VDB770) send an H.264 fmtp line with no profile-level-id
  // at all, which the decoder reads as the RFC 6184 default (Baseline 1.0) and iOS renders
  // black, so the id is also added to any H.264 payload that lacks one (#112).
  _patchAppleOfferSdp(sdp) {
    if (!sdp) return sdp;
    sdp = sdp.replace(/profile-level-id=[0-9a-fA-F]{6}/g, "profile-level-id=42e01f");
    for (const m of [...sdp.matchAll(/a=rtpmap:(\d+) H264\/90000/gi)]) {
      const pt = m[1];
      const fmtp = new RegExp(`a=fmtp:${pt} ([^\\r\\n]*)`);
      const f = sdp.match(fmtp);
      if (f) {
        if (!/profile-level-id/i.test(f[1])) sdp = sdp.replace(fmtp, `a=fmtp:${pt} ${f[1]};profile-level-id=42e01f`);
      } else {
        sdp = sdp.replace(m[0], `${m[0]}\r\na=fmtp:${pt} profile-level-id=42e01f`);
      }
    }
    return sdp;
  }

  setConfig(config) {
    if (!config.entity) throw new Error("Entity required");
    if (this.config && this.config.entity !== config.entity) {
      // Tokens can change while the signaling host stays identical. Retire
      // the old camera before requesting another entity's credentials.
      clearTimeout(this._requestTimeout);
      clearTimeout(this._retryTimer);
      this._retryTimer = null;
      this._requesting = false;
      this._retryCount = 0;
      this._retryWindow = [];
      this._teardownStream();
    }
    this.config = config;
    this._entityId = config.entity;
    this._requestSerial += 1;
    this._secureConfig = null;
    this._log("setConfig");
  }

  set hass(hass) {
    this._hass = hass;
    const entityId = this.config?.entity;
    if (!entityId || !this.isConnected) return;

    this._entityId = entityId;

    const stateObj = hass.states[entityId];
    if (!stateObj) {
      this._log("Entity not found");
      return;
    }

    let config = this._secureConfig;
    // Allow card config to override the Janus stream ID (useful for cameras
    // where the API doesn't expose the correct mountpoint ID).
    if (config && this.config?.janusStreamId != null) {
      config = { ...config, janusStreamId: this.config.janusStreamId };
    }
    const isValid = this.isConfigValid(config);

    this._log(
      "hass update",
      "streamType=",
      config?.streamType,
      "valid=",
      isValid,
      "connected=",
      this._connected,
      "connecting=",
      this._connecting,
      "requesting=",
      this._requesting
    );

    if (!isValid) {
      if (!this._requesting && !this._connecting && !this._retryTimer && this._retryCount < this._maxRetries) {
        this._requestTokens("No valid config");
      }
      return;
    }

    const streamTypeChanged =
      config?.streamType !== this._currentConfig?.streamType;

    // Only restart for structural changes (URL/stream type), not token rotation.
    const isStructuralChange = streamTypeChanged ||
      config?.signallingServerUrl !== this._currentConfig?.signallingServerUrl ||
      config?.janusGatewayUrl !== this._currentConfig?.janusGatewayUrl ||
      config?.janusStreamId !== this._currentConfig?.janusStreamId;

    const shouldStartFresh =
      !this._connected &&
      !this._connecting;

    const shouldRestart =
      isStructuralChange &&
      (this._connected || this._connecting);

    if (shouldRestart) {
      this._log("Config changed, restarting stream");
      this._teardownStream(false);
      this.renderVideo();
      this.startStream(config);
      return;
    }

    if (shouldStartFresh) {
      this._log("Valid config present, starting fresh stream");
      if (!this.querySelector?.("video")) this.renderVideo();
      this.startStream(config);
      return;
    }
  }

  isConfigValid(config) {
    if (!config) return false;

    if (config.streamType === "janus" || config.janusGatewayUrl) {
      return !!(config.janusGatewayUrl && config.janusToken);
    }

    return !!(
      config.signallingServerUrl &&
      config.signallingServerToken &&
      config.cameraAuthToken
    );
  }

  renderPlaceholder(msg) {
    if (this._connected) return;
    this.innerHTML = `<ha-card><div style="padding:16px;text-align:center">${msg}</div></ha-card>`;
  }

  renderVideo() {
    this.innerHTML = `
      <ha-card style="position:relative;background:#000">
        <style>
          ha-card:fullscreen { width:100vw; height:100vh; display:flex; align-items:center; }
          ha-card:fullscreen video { max-height:100vh; object-fit:contain; }
        </style>
        <video autoplay playsinline muted style="width:100%;height:auto;background:#000;display:block"></video>
        <button type="button" aria-label="Toggle fullscreen" title="Toggle fullscreen"
          style="position:absolute;right:8px;bottom:8px;padding:8px;border:0;border-radius:4px;background:#0009;color:#fff;cursor:pointer">⛶</button>
      </ha-card>
    `;
    this.querySelector("button").addEventListener("click", () => this._toggleFullscreen());
  }

  async _toggleFullscreen() {
    const frame = this.querySelector("ha-card");
    const video = this.querySelector("video");
    try {
      if (document.fullscreenElement) await document.exitFullscreen();
      else if (frame?.requestFullscreen) await frame.requestFullscreen();
      else if (video?.webkitEnterFullscreen) video.webkitEnterFullscreen();
    } catch {
      this._log("Fullscreen unavailable");
    }
  }

  _showReconnectButton(message = "Stream unavailable") {
    this.innerHTML = `
      <ha-card>
        <div style="padding:16px;text-align:center">
          <div style="margin-bottom:12px;color:#888">${message}</div>
          <button id="reconnect-btn" style="padding:8px 20px;background:var(--primary-color,#03a9f4);color:#fff;border:none;border-radius:4px;cursor:pointer;font-size:14px">Reconnect</button>
        </div>
      </ha-card>`;

    this.querySelector("#reconnect-btn").addEventListener("click", () => {
      this._log("Manual reconnect");
      this._retryCount = 0;
      this._retryWindow = [];
      this._requesting = false;
      this._connecting = false;
      this._connected = false;
      this._currentConfig = null;

      if (this._retryTimer) {
        clearTimeout(this._retryTimer);
        this._retryTimer = null;
      }

      this._requestTokens("Manual reconnect");
    });
  }

  _scheduleRetry(reason) {
    if (this._retryTimer || !this.isConnected) return;

    // A retry starts a new session, never a replay of rejected credentials.
    // Invalidate pending callbacks before closing either transport.
    clearTimeout(this._requestTimeout);
    this._requestSerial += 1;
    this._requesting = false;
    this._secureConfig = null;
    this._teardownStream();

    // Also limit repeated short-lived successes: they must not turn a kiosk
    // into an endless reconnect loop by continually renewing its retry budget.
    const now = Date.now();
    this._retryWindow = this._retryWindow.filter((at) => now - at < 10 * 60 * 1000);
    if (this._retryCount >= this._maxRetries || this._retryWindow.length >= 10) {
      this._retryCount = this._maxRetries;
      this._log("Max retries reached", reason);
      this._showReconnectButton(`Stream unavailable (${reason})`);
      return;
    }

    this._retryCount += 1;
    this._retryWindow.push(now);
    this._log(
      `Scheduling retry ${this._retryCount}/${this._maxRetries} in ${this._retryDelayMs}ms`,
      reason
    );

    this.renderPlaceholder(`Reconnecting... (${this._retryCount}/${this._maxRetries})`);

    this._retryTimer = setTimeout(() => {
      this._retryTimer = null;
      this._requestTokens(reason);
    }, this._retryDelayMs);
  }

  _requestTokens(reason) {
    if (this._requesting || !this.isConnected) return;

    this._log("Requesting tokens", reason);
    this._requesting = true;

    clearTimeout(this._requestTimeout);
    const requestEntity = this.config.entity;
    const requestSerial = ++this._requestSerial;
    this._requestTimeout = setTimeout(() => {
      if (requestSerial !== this._requestSerial) return;
      this._log("Token request timed out");
      this._requestSerial += 1;
      this._requesting = false;
      this._scheduleRetry("Token timeout");
    }, 15000);

    this._hass.connection.sendMessagePromise({
      type: "alarmdotcom/webrtc_config",
      entity_id: requestEntity,
    }).then((config) => {
      if (this.config.entity !== requestEntity || requestSerial !== this._requestSerial) return;
      clearTimeout(this._requestTimeout);
      this._requesting = false;
      if (!this.isConfigValid(config)) {
        this._scheduleRetry("Invalid stream configuration");
        return;
      }
      this._secureConfig = config;
      this.hass = this._hass;
    }).catch((error) => {
      if (this.config.entity !== requestEntity || requestSerial !== this._requestSerial) return;
      clearTimeout(this._requestTimeout);
      if (error?.code === "mobile_opt_in_required") {
        this._requesting = false;
        this.renderPlaceholder("Enable mobile live view for this ADC-VDB105 in Alarm.com integration options.");
        return;
      }
      this._log("WebRTC credential request failed");
      this._requesting = false;
      this._scheduleRetry("Credential request failed");
    });

    if (!this._keepViewRenewal) this.renderPlaceholder("Refreshing session...");
  }

  _renewConnectedJanus(reason) {
    // APK live view stays up until a real disconnect or the 15-minute relay
    // lifetime. A web proxy timeout is a session replacement, not a card reset.
    if (!this._connected || !this.querySelector?.("video")) {
      this._scheduleRetry(reason);
      return;
    }
    if (this._retryTimer || !this.isConnected) return;

    const now = Date.now();
    this._retryWindow = this._retryWindow.filter((at) => now - at < 10 * 60 * 1000);
    if (this._retryCount >= this._maxRetries || this._retryWindow.length >= 10) {
      this._keepViewRenewal = false;
      this._teardownStream(false);
      this._scheduleRetry(reason);
      return;
    }

    this._retryCount += 1;
    this._retryWindow.push(now);
    this._keepViewRenewal = true;
    this._teardownStream(false, true);
    this._requestTokens(reason);
  }

  _retainAdvancingMedia(ws, pc, generation) {
    // Signaling and RTP have separate lifetimes. A closed websocket does not
    // justify stopping a connected peer whose decoded video is still moving.
    if (generation !== this._streamGeneration || this.ws !== ws || this.pc !== pc ||
        !this._connected || this._lastMediaProgress === null ||
        performance.now() - this._lastMediaProgress > 10000 ||
        !["connected", "completed", "disconnected"].includes(pc.iceConnectionState) ||
        pc.connectionState === "closed") return false;
    ws.onclose = null;
    ws.onmessage = null;
    ws.onerror = null;
    this.ws = null;
    if (this._janusKeepalive) {
      clearInterval(this._janusKeepalive);
      this._janusKeepalive = null;
    }
    // Keep the existing media-progress monitor. It will recover if RTP stops;
    // there is no credential replay, replacement peer or extra retry timer.
    this._log("Signaling closed; preserving advancing video");
    return true;
  }

  _teardownStream(resetConfig = true, keepView = false) {
    // Invalidate old callbacks before closing: a late close must not kill a replacement stream.
    this._streamGeneration += 1;
    this._removeMediaMonitor?.();
    this._removeMediaMonitor = null;
    clearTimeout(this._mediaTimer);
    this._mediaTimer = null;
    this._lastMediaProgress = null;
    this._cancelSocketOpen?.();
    this._cancelSocketOpen = null;
    this._cancelIceGather?.();
    this._cancelIceGather = null;
    clearTimeout(this._stableTimer);
    this._stableTimer = null;
    if (this._janusKeepalive) {
      clearInterval(this._janusKeepalive);
      this._janusKeepalive = null;
    }

    if (this.pc) {
      try {
        this.pc.ontrack = null;
        this.pc.onicecandidate = null;
        this.pc.oniceconnectionstatechange = null;
        this.pc.onicecandidateerror = null;
        this.pc.onconnectionstatechange = null;
        this.pc.close();
      } catch (e) {}
      this.pc = null;
    }

    if (this.ws) {
      try {
        this.ws.onclose = null;
        this.ws.onmessage = null;
        this.ws.onerror = null;
        this.ws.close();
      } catch (e) {}
      this.ws = null;
    }

    const video = this.querySelector?.("video");
    if (!keepView) {
      try { video?.pause?.(); } catch { /* Detached media may already be unavailable. */ }
      try {
        for (const track of video?.srcObject?.getTracks?.() || []) {
          try { track.stop(); } catch { /* Continue releasing the other tracks. */ }
        }
      } catch { /* Some media shims do not expose tracks. */ }
      if (video) video.srcObject = null;
    }
    this._connected = false;
    this._connecting = false;
    this.remoteId = null;
    if (!keepView) this._keepViewRenewal = false;

    if (resetConfig) {
      this._currentConfig = null;
    }
  }

  _markConnected() {
    this._connected = true;
    this._connecting = false;
    this._requesting = false;
    // Receiving a track is not proof of a stable stream. Brief connections
    // used to reset the counter immediately, repeating "1/5" forever (#177).
    if (!this._stableTimer) {
      const generation = this._streamGeneration;
      this._stableTimer = setTimeout(() => {
        if (generation !== this._streamGeneration) return;
        this._stableTimer = null;
        if (generation === this._streamGeneration && this._connected && this.isConnected &&
            this._lastMediaProgress !== null && performance.now() - this._lastMediaProgress < 10000 &&
            (this.pc?.connectionState === "connected" ||
             ["connected", "completed"].includes(this.pc?.iceConnectionState))) {
          this._retryCount = 0;
        }
      }, 30000);
    }

    clearTimeout(this._requestTimeout);

    if (this._retryTimer) {
      clearTimeout(this._retryTimer);
      this._retryTimer = null;
    }
  }

  _startMediaMonitor(generation) {
    // ICE/signaling can remain connected after video freezes. Check decoded
    // frame progress, falling back to the media clock on older browsers.
    // These browser recovery budgets are not vendor credential lifetimes.
    this._removeMediaMonitor?.();
    clearTimeout(this._mediaTimer);
    this._lastMediaProgress = null;
    const video = this.querySelector("video");
    const progress = () => {
      try {
        const frames = video?.getVideoPlaybackQuality?.().totalVideoFrames;
        if (Number.isFinite(frames)) return frames;
      } catch { /* Older media implementations may not expose frame counts. */ }
      if (Number.isFinite(video?.webkitDecodedFrameCount)) return video.webkitDecodedFrameCount;
      return Number.isFinite(video?.currentTime) ? video.currentTime : null;
    };
    let previous = progress();
    let lastProgress = performance.now();
    let suspended = false;
    const visibilityChanged = () => {
      if (generation !== this._streamGeneration) return;
      lastProgress = performance.now();
      previous = progress();
      suspended = true;
    };
    document.addEventListener("visibilitychange", visibilityChanged);
    this._removeMediaMonitor = () => {
      clearTimeout(this._mediaTimer);
      this._mediaTimer = null;
      document.removeEventListener("visibilitychange", visibilityChanged);
    };
    const check = () => {
      if (generation !== this._streamGeneration) return;
      this._mediaTimer = null;
      const now = performance.now();
      const current = progress();
      const advancing = current !== null && current !== previous;
      const suspend = !this.isConnected || document.hidden || (this._connected && video?.paused && !video.ended);
      if (!suspend && !suspended && current !== null && current !== previous) this._lastMediaProgress = now;
      if (suspend || suspended || (current !== null && current !== previous)) lastProgress = now;
      suspended = suspend;
      previous = current;
      const media = { media_progress: suspend ? "suspended" : current === null ? "unavailable" : advancing ? "advancing" : "stalled",
        stalled_ms: Math.max(0, Math.floor(now - lastProgress)) };
      void this._sampleDiagnostics(this.pc, generation, media);
      // Missing browser counters and missing signaling are not proof of RTP loss.
      const transportLost = ["disconnected", "failed", "closed"].includes(this.pc?.iceConnectionState) ||
        ["disconnected", "failed", "closed"].includes(this.pc?.connectionState);
      if (!suspend && now - lastProgress >= 30000 && (!this._connected || current !== null || transportLost)) {
        this._diagnostic("media_stall", { ...media, ice_state: this.pc?.iceConnectionState, connection_state: this.pc?.connectionState });
        this._scheduleRetry(this._connected ? "Video stalled" : "Stream startup timeout");
        return;
      }
      this._mediaTimer = setTimeout(check, 5000);
    };
    this._mediaTimer = setTimeout(check, 5000);
  }

  _signalingHandler(generation, handler) {
    // Event dispatch does not await promises. Consume negotiation failures so
    // rejected SDP cannot leave a stuck peer or leak payloads via the console.
    return async (event) => {
      const ws = this.ws;
      if (generation !== this._streamGeneration || !ws) return;
      try {
        await handler(event);
      } catch {
        if (generation === this._streamGeneration && this.ws === ws) this._scheduleRetry("Signaling negotiation failed");
      }
    };
  }

  async startStream(config) {
    if (this._connecting) return;

    this._connecting = true;
    const generation = this._streamGeneration;
    this._currentConfig = config;
    this._startMediaMonitor(generation);

    this._log("Starting stream");

    try {
      if (config.streamType === "janus" || config.janusGatewayUrl) {
        this._log(">>> USING JANUS <<<");
        await this._startJanus(config);
      } else {
        this._log(">>> USING LEGACY <<<");
        await this._startLegacy(config);
      }
    } catch (err) {
      if (generation !== this._streamGeneration) return;
      this._log("startStream failed", err);
      this._teardownStream(false);
      this._requesting = false;
      this._scheduleRetry("startStream failed");
    }
  }

  async _addRemoteCandidate(pc, candidate, generation) {
    if (generation !== this._streamGeneration || pc !== this.pc) return;
    // Janus can trickle before its offer. Browsers reject those candidates
    // until setRemoteDescription completes; retain them for this peer only.
    const value = candidate?.completed ? null : candidate;
    if (!pc.remoteDescription) {
      const pending = this._remoteCandidates.get(pc) || [];
      pending.push(value);
      this._remoteCandidates.set(pc, pending);
      return;
    }
    await pc.addIceCandidate(value);
  }

  async _setRemoteDescription(pc, description, generation) {
    await pc.setRemoteDescription(description);
    if (generation !== this._streamGeneration || pc !== this.pc) return;
    const pending = this._remoteCandidates.get(pc) || [];
    this._remoteCandidates.delete(pc);
    for (const candidate of pending) {
      if (generation !== this._streamGeneration || pc !== this.pc) return;
      try {
        await pc.addIceCandidate(candidate);
      } catch {
        // One unusable candidate must not discard other viable routes.
        this._log("Queued ICE candidate rejected");
      }
    }
  }

  async _startLegacy(config) {
    const generation = this._streamGeneration;
    const pc = new RTCPeerConnection({
      iceServers: config.iceServers || [],
    });
    this.pc = pc;
    pc.onicecandidateerror = (event) => {
      if (generation === this._streamGeneration) this._diagnostic("ice_candidate_error", { error_code: event.errorCode });
    };
    pc.onconnectionstatechange = () => {
      if (generation !== this._streamGeneration || pc !== this.pc) return;
      this._diagnostic("ice_state", { connection_state: pc.connectionState, ice_state: pc.iceConnectionState });
      // Do not interrupt recently advancing media solely on an aggregate state.
      // Terminal ICE still recovers immediately; the watchdog bounds real stalls.
      const recentlyAdvancing = this._lastMediaProgress !== null &&
        performance.now() - this._lastMediaProgress <= 10000 &&
        ["connected", "completed"].includes(pc.iceConnectionState);
      const media = this.querySelector?.("video");
      const suspended = !this.isConnected || document.hidden ||
        (this._connected && media?.paused && !media.ended);
      if (pc.connectionState === "closed" ||
          (pc.connectionState === "failed" && !recentlyAdvancing && !suspended)) {
        this._scheduleRetry("Peer connection ended");
      }
    };

    const video = this.querySelector("video");

    const attemptPlay = async () => {
      if (video && (video.paused || video.ended)) {
        try {
          video.muted = true;
          await video.play();
          this._log("Legacy play success");
        } catch (e) {
          this._log("Legacy play failed", e);
        }
      }
    };

    pc.ontrack = (e) => {
      if (generation !== this._streamGeneration) return;
      if (!video.srcObject) {
        video.srcObject = e.streams[0];
        this._markConnected();
      }
      this._log("Legacy track received");
      attemptPlay();
    };

    pc.oniceconnectionstatechange = () => {
      if (generation !== this._streamGeneration) return;
      const s = pc.iceConnectionState;
      this._diagnostic("ice_state", { ice_state: s, connection_state: pc.connectionState });
      this._log("Legacy ICE state", s);
      // DISCONNECTED is recoverable; let ICE and the media watchdog settle it.
      if (s === "failed" || s === "closed") {
        this._teardownStream(false);
        this._scheduleRetry(`Legacy ICE ${s}`);
      }
    };

    const ws = new WebSocket(
      `${config.signallingServerUrl}/${config.signallingServerToken}`
    );
    this.ws = ws;

    ws.onopen = () => {
      if (generation !== this._streamGeneration) return;
      this._log("Legacy WS connected");
      ws.send("HELLO 2.0.1");
    };

    ws.onerror = (err) => {
      this._log("Legacy WS error", err);
    };

    ws.onmessage = this._signalingHandler(generation, async (msg) => {
      if (generation !== this._streamGeneration) return;
      if (msg.data.startsWith("HELLO")) {
        ws.send(`START_SESSION ${config.cameraAuthToken}`);
        return;
      }

      if (msg.data.startsWith("SESSION_STARTED")) {
        return;
      }

      let data;
      try {
        data = JSON.parse(msg.data);
      } catch {
        return;
      }

      if (data.error) {
        // Use a fixed reason: server errors may include sensitive session data.
        this._scheduleRetry("Signaling rejected session");
        return;
      }

      if (data.sdp?.type === "offer") {
        let remoteOffer = data.sdp;

        if (this._isAppleClient() && remoteOffer?.sdp) {
          this._log("Patching legacy offer SDP for Apple client");
          remoteOffer = {
            type: remoteOffer.type,
            sdp: this._patchAppleOfferSdp(remoteOffer.sdp),
          };
        }

        await this._setRemoteDescription(pc, remoteOffer, generation);
        if (generation !== this._streamGeneration) return;
        const answer = await pc.createAnswer();
        if (generation !== this._streamGeneration) return;
        await pc.setLocalDescription(answer);
        if (generation !== this._streamGeneration) return;

        // Wait for ICE gathering to complete before sending answer,
        // so the SDP includes TURN relay candidates.
        await new Promise((resolve) => {
          if (pc.iceGatheringState === "complete") {
            resolve();
            return;
          }
          let timer;
          const finish = () => {
            clearTimeout(timer);
            pc.removeEventListener("icegatheringstatechange", onStateChange);
            if (this._cancelIceGather === finish) this._cancelIceGather = null;
            resolve();
          };
          const onStateChange = () => {
            if (pc.iceGatheringState === "complete") finish();
          };
          this._cancelIceGather?.();
          this._cancelIceGather = finish;
          pc.addEventListener("icegatheringstatechange", onStateChange);
          timer = setTimeout(finish, 5000);
        });

        if (generation !== this._streamGeneration || pc !== this.pc) return;
        ws.send(
          JSON.stringify({
            to: data.from,
            sdp: pc.localDescription,
          })
        );
      }

      if (data.ice) {
        try {
          await this._addRemoteCandidate(pc, data.ice, generation);
        if (generation !== this._streamGeneration) return;
        } catch (e) {
          this._log("Failed to add ICE candidate", e);
        }
      }
    });

    ws.onclose = () => {
      if (generation !== this._streamGeneration || this.ws !== ws) return;
      if (this._retainAdvancingMedia(ws, pc, generation)) return;
      const wasConnected = this._connected;
      this._log("Legacy WS closed");
      this._connected = false;
      this._connecting = false;
      this._requesting = false;
      this._teardownStream(false);
      this._scheduleRetry(
        wasConnected ? "Legacy stream ended" : "Legacy WS closed before connection"
      );
    };
  }

  _startJanusKeepalive(ws, sessionId, send) {
    // Janus kills sessions after 60s without a keepalive. Ping every 25s.
    const interval = setInterval(() => {
      if (!ws || ws.readyState !== WebSocket.OPEN) {
        clearInterval(interval);
        return;
      }
      send({ janus: "keepalive", session_id: sessionId });
    }, 25000);
    return interval;
  }


  _buildJanusUrlCandidates(config) {
    return config.janusGatewayUrl ? [config.janusGatewayUrl] : [];
  }

  _connectJanusWebSocket(url) {
    return new Promise((resolve, reject) => {
      let settled = false;
      let ws;
      let timer;

      try {
        ws = new WebSocket(url, ["janus-protocol"]);
      } catch (err) {
        reject(err);
        return;
      }

      const cleanup = () => {
        clearTimeout(timer);
        if (this._cancelSocketOpen === cancel) this._cancelSocketOpen = null;
        ws.onopen = null;
        ws.onerror = null;
        ws.onclose = null;
      };

      const fail = (err) => {
        if (settled) return;
        settled = true;
        cleanup();
        try {
          ws.close();
        } catch (e) {}
        reject(err);
      };

      const cancel = () => fail(new Error("WebSocket opening cancelled"));
      this._cancelSocketOpen?.();
      this._cancelSocketOpen = cancel;
      ws.onopen = () => {
        if (settled) return;
        settled = true;
        cleanup();
        resolve(ws);
      };

      ws.onerror = (err) => {
        fail(err || new Error("WebSocket error"));
      };

      ws.onclose = () => {
        fail(new Error("WebSocket closed before open"));
      };

      timer = setTimeout(() => {
        fail(new Error("WebSocket open timeout"));
      }, 5000);
    });
  }

  async _openJanusWebSocket(config) {
    const candidates = this._buildJanusUrlCandidates(config);
    let lastError = null;

    for (const url of candidates) {
      this._log("Trying Janus WS URL", url);
      try {
        const ws = await this._connectJanusWebSocket(url);
        this._log("Janus WS opened", url);
        return ws;
      } catch (err) {
        lastError = err;
        this._log("Janus WS candidate failed", url, err);
      }
    }

    throw lastError || new Error("No Janus WebSocket URL could be opened");
  }

  async _startJanus(config) {
    const generation = this._streamGeneration;
    const pc = new RTCPeerConnection({
      iceServers: config.iceServers || [],
    });
    this.pc = pc;
    pc.onicecandidateerror = (event) => {
      if (generation === this._streamGeneration) this._diagnostic("ice_candidate_error", { error_code: event.errorCode });
    };
    pc.onconnectionstatechange = () => {
      if (generation !== this._streamGeneration || pc !== this.pc) return;
      this._diagnostic("ice_state", { connection_state: pc.connectionState, ice_state: pc.iceConnectionState });
      // Do not interrupt recently advancing media solely on an aggregate state.
      // Terminal ICE still recovers immediately; the watchdog bounds real stalls.
      const recentlyAdvancing = this._lastMediaProgress !== null &&
        performance.now() - this._lastMediaProgress <= 10000 &&
        ["connected", "completed"].includes(pc.iceConnectionState);
      const media = this.querySelector?.("video");
      const suspended = !this.isConnected || document.hidden ||
        (this._connected && media?.paused && !media.ended);
      if (pc.connectionState === "closed" ||
          (pc.connectionState === "failed" && !recentlyAdvancing && !suspended)) {
        this._scheduleRetry("Peer connection ended");
      }
    };

    const video = this.querySelector("video");

    const attemptPlay = async () => {
      if (video && (video.paused || video.ended)) {
        try {
          video.muted = true;
          await video.play();
          this._log("Janus play success");
        } catch (e) {
          this._log("Janus play failed", e);
        }
      }
    };

    pc.ontrack = (e) => {
      if (generation !== this._streamGeneration) return;
      const stream = e.streams[0];
      if (this._keepViewRenewal && video.srcObject && video.srcObject !== stream) {
        try {
          for (const track of video.srcObject.getTracks?.() || []) {
            try { track.stop(); } catch { /* Continue releasing the other tracks. */ }
          }
        } catch { /* Some media shims do not expose tracks. */ }
      }
      if (!video.srcObject || this._keepViewRenewal) video.srcObject = stream;
      this._markConnected();
      this._keepViewRenewal = false;
      this._log("Janus track received");
      attemptPlay();
    };

    pc.oniceconnectionstatechange = () => {
      if (generation !== this._streamGeneration) return;
      const s = pc.iceConnectionState;
      this._diagnostic("ice_state", { ice_state: s, connection_state: pc.connectionState });
      this._log("Janus ICE state", s);
      // DISCONNECTED is recoverable; let ICE and the media watchdog settle it.
      if (s === "failed" || s === "closed") {
        this._teardownStream(false);
        this._scheduleRetry(`Janus ICE ${s}`);
      }
    };

    const ws = await this._openJanusWebSocket(config);
    if (generation !== this._streamGeneration) {
      ws.close();
      return;
    }
    this.ws = ws;

    let sessionId = null;
    let handleId = null;
    let streamId = config.janusStreamId ?? null;
    // For proxy streams, we need to create the mountpoint first before watching.
    // proxyUrl is the media_uri Janus uses to pull the stream from the camera.
    // Always create the mountpoint for proxy streams — the Janus stream ID is dynamic per session.
    const needsCreate = !!(config.proxyUrl);
    let mountpointCreated = false;
    // Both APKs keep a relayed live session for TURN_TIMEOUT_MS = 900000.
    // Request that same 900-second lifetime. A shorter camera hint is the
    // Janus 180-second default, not the APK relay lifetime.
    const timeoutSeconds = 900;
    let proxyStarted = null;
    const reportEnd = (reason) => {
      if (proxyStarted === null || generation !== this._streamGeneration) return;
      this._diagnostic("janus_proxy_end", {
        proxy_end: reason, proxy_timeout_s: timeoutSeconds,
        proxy_age_ms: Math.round(performance.now() - proxyStarted),
      });
      proxyStarted = null;
    };

    const send = (msg) => {
      if (!ws || ws.readyState !== WebSocket.OPEN) return;
      const payload = {
        ...msg,
        token: config.janusToken,
        transaction: Math.random().toString(36).slice(2),
      };
      this._log("Janus send", payload);
      ws.send(JSON.stringify(payload));
    };

    this._log("Janus WS connected");

    send({ janus: "create" });

    ws.onerror = (err) => {
      this._log("Janus WS error", err);
    };

    ws.onmessage = this._signalingHandler(generation, async (event) => {
      if (generation !== this._streamGeneration) return;
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch (err) {
        this._log("Janus parse failed", event.data, err);
        return;
      }

      this._log("Janus message", msg);

      if (msg.janus === "success" && !sessionId) {
        sessionId = msg.data?.id;
        this._log("Janus session created", sessionId);
        this._janusKeepalive = this._startJanusKeepalive(ws, sessionId, send);

        send({
          janus: "attach",
          session_id: sessionId,
          plugin: "janus.plugin.streaming",
        });
        return;
      }

      if (msg.janus === "success" && sessionId && !handleId) {
        handleId = msg.data?.id;
        this._log("Janus handle attached", handleId);

        if (needsCreate) {
          // Step 1: create the mountpoint so Janus pulls the stream from the camera.
          // The response will contain the assigned stream ID which we then use to watch.
          this._log("Janus creating proxy mountpoint");
          proxyStarted = performance.now();
          this._diagnostic("janus_proxy_create", { proxy_timeout_s: timeoutSeconds });
          send({
            janus: "message",
            session_id: sessionId,
            handle_id: handleId,
            body: {
              request: "create",
              type: "rtp",
              media_uri: config.proxyUrl,
              name: `${config.janusToken?.split(",")[0] ?? "stream"}_Live`,
              is_private: true,
              streaming_type: "Live",
              video: true,
              videoport: 0,
              videopt: 126,
              videortpmap: "H264/90000",
              timeout_seconds: timeoutSeconds,
              max_timeout_seconds: 900,
            },
          });
        } else {
          send({
            janus: "message",
            session_id: sessionId,
            handle_id: handleId,
            body: {
              request: "watch",
              id: streamId,
              token: config.janusToken,
              audio: true,
              video: true,
            },
          });
        }
        return;
      }

      // Handle the "create" mountpoint response — extract the assigned stream ID
      // then immediately send the "watch" request with it.
      if (msg.janus === "success" && sessionId && handleId && needsCreate && !mountpointCreated) {
        const createdId = msg.plugindata?.data?.stream?.id ?? msg.data?.id ?? msg.plugindata?.data?.id;
        if (createdId) {
          mountpointCreated = true;
          streamId = createdId;
          this._log("Janus mountpoint created, streamId", streamId);
          send({
            janus: "message",
            session_id: sessionId,
            handle_id: handleId,
            body: {
              request: "watch",
              id: streamId,
              token: config.janusToken,
              audio: true,
              video: true,
            },
          });
          return;
        }
      }

      if (msg.janus === "ack") {
        return;
      }

      if (msg.janus === "event") {
        const pluginData = msg.plugindata?.data;
        if (pluginData?.error) {
          reportEnd("plugin_error");
          this._log("Janus plugin error", pluginData.error_code, pluginData.error);
          this._teardownStream(false);
          this._scheduleRetry("Janus plugin error");
          return;
        }
        // Non-error events (e.g. status updates) — fall through to JSEP check below
      }

      if (msg.jsep) {
        this._log("Janus JSEP received");

        let remoteJsep = msg.jsep;
        if (this._isAppleClient() && remoteJsep?.sdp) {
          this._log("Patching Janus offer SDP for Apple client");
          remoteJsep = { type: remoteJsep.type, sdp: this._patchAppleOfferSdp(remoteJsep.sdp) };
        }

        await this._setRemoteDescription(pc, remoteJsep, generation);
        if (generation !== this._streamGeneration) return;

        const answer = await pc.createAnswer();
        if (generation !== this._streamGeneration) return;
        await pc.setLocalDescription(answer);
        if (generation !== this._streamGeneration) return;

        send({
          janus: "message",
          session_id: sessionId,
          handle_id: handleId,
          body: { request: "start" },
          jsep: pc.localDescription,
        });
        return;
      }

      if (msg.candidate) {
        try {
          await this._addRemoteCandidate(pc, msg.candidate, generation);
        if (generation !== this._streamGeneration) return;
        } catch (err) {
          this._log("Failed to add Janus candidate", err);
        }
        return;
      }

      if (msg.janus === "webrtcup") {
        this._log("Janus WebRTC up");
        return;
      }

      if (msg.janus === "media") {
        this._log("Janus media event", msg);
        return;
      }

      if (msg.janus === "timeout") {
        reportEnd("timeout");
        this._renewConnectedJanus("Janus session timeout");
        return;
      }

      if (msg.janus === "hangup") {
        reportEnd("hangup");
        this._log("Janus hangup", msg);
        this._renewConnectedJanus("Janus hangup");
        return;
      }

      if (msg.janus === "detached") {
        reportEnd("detached");
        this._log("Janus detached", msg);
        this._renewConnectedJanus("Janus detached");
        return;
      }

      if (msg.janus === "error") {
        reportEnd("error");
        this._log("Janus error", msg);
        this._teardownStream(false);
        this._scheduleRetry("Janus error");
        return;
      }
    });

    pc.onicecandidate = (e) => {
      if (generation !== this._streamGeneration) return;
      if (e.candidate && sessionId && handleId) {
        send({
          janus: "trickle",
          session_id: sessionId,
          handle_id: handleId,
          candidate: e.candidate,
        });
      }
    };

    ws.onclose = () => {
      reportEnd("socket_closed");
      if (generation !== this._streamGeneration || this.ws !== ws) return;
      // Janus sessions require a live control transport/keepalive or an explicit
      // reclaim. Retaining orphaned RTP without either is not session recovery.
      const wasConnected = this._connected;
      this._log("Janus WS closed");
      this._connected = false;
      this._connecting = false;
      this._requesting = false;
      this._teardownStream(false);
      this._scheduleRetry(
        wasConnected ? "Janus stream ended" : "Janus WS closed before connection"
      );
    };
  }

  connectedCallback() {
    // Lovelace reparents cards during phone rotation. Keep the peer connection
    // alive if the same card returns within one second, then resume playback.
    clearTimeout(this._disconnectGrace);
    this._disconnectGrace = null;
    const video = this.querySelector("video");
    if (video?.srcObject && video.paused) video.play().catch(() => {});
    // A genuine dashboard return gets a fresh retry budget. Reparenting an
    // active stream during rotation must keep its existing session intact.
    if (this._wasRemoved) {
      this._retryCount = 0;
      this._retryWindow = [];
      this._wasRemoved = false;
    }
    if (this._hass) this.hass = this._hass;
  }

  disconnectedCallback() {
    clearTimeout(this._disconnectGrace);
    this._disconnectGrace = setTimeout(() => {
      this._disconnectGrace = null;
      if (this.isConnected) return;
      this._wasRemoved = true;
      clearTimeout(this._requestTimeout);
      clearTimeout(this._retryTimer);
      this._retryTimer = null;
      this._requestSerial += 1;
      this._secureConfig = null;
      this._teardownStream();
      this._requesting = false;
      this._connecting = false;
    }, 1000);
  }
}

if (!customElements.get("alarm-webrtc-card")) {
  customElements.define("alarm-webrtc-card", AlarmWebRTCCard);
}
