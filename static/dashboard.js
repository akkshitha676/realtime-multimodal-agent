import { Vision } from "./vision.js";

const el = id => document.getElementById(id);
const preview = el("preview");
const limits = { capturePackets: 600, playbackSeconds: 30, turns: 3600 };
let config;
let session;
let benchmark;

function indicator(id, on) {
  el(id).dataset.state = on ? "active" : "idle";
}

function status(label, state) {
  el("connection").textContent = label;
  el("connection").dataset.state = state;
}

function showMs(id, value) {
  el(id).textContent = Number.isFinite(value) ? Math.round(value) + " ms" : "-";
}

function statsView(stats) {
  for (const key of ["captured", "accepted", "rejected"]) el(key).textContent = stats[key];
  el("reduction").textContent = stats.captured ? (100 * stats.rejected / stats.captured).toFixed(1) + "%" : "-";
}

function remember(map, id, value, limit) {
  map.set(id, value);
  if (map.size > limit) map.delete(map.keys().next().value);
}

function transcript(event, cut) {
  if (!event.text || (event.role === "assistant" && cut.has(event.response_id))) return;
  const log = el("transcript");
  const existing = event.response_id && [...log.children].find(row =>
    row.dataset.response === event.response_id && row.dataset.role === event.role);
  if (existing) {
    existing.querySelector("span").textContent = event.text;
    return;
  }
  log.querySelector(".empty")?.remove();
  const row = document.createElement("div");
  row.className = "message";
  if (event.response_id) row.dataset.response = event.response_id;
  row.dataset.role = event.role;
  const role = document.createElement("strong");
  role.textContent = event.role === "assistant" ? "Agent" : "You";
  const text = document.createElement("span");
  text.textContent = event.text;
  row.append(role, text);
  log.append(row);
  if (log.children.length > 100) log.firstElementChild.remove();
  log.scrollTop = log.scrollHeight;
}

function stop(notice) {
  const s = session;
  if (!s) return;
  session = null;
  clearTimeout(s.openTimeout);
  s.vision?.stop();
  s.socket?.close();
  s.stream?.getTracks().forEach(track => track.stop());
  if (s.node) s.node.port.onmessage = null;
  if (s.playback) {
    for (const segment of s.playback.sources.values()) clearTimeout(segment.timer);
    s.playback.sources.clear();
  }
  s.context?.close().catch(() => {});
  preview.srcObject = null;
  el("placeholder").hidden = false;
  el("camera-state").textContent = "Off";
  el("start").disabled = !config?.configured;
  el("start").textContent = notice ? "Retry session" : "Start session";
  el("stop").disabled = true;
  el("microphone-device").disabled = false;
  el("microphone-level").value = 0;
  el("microphone-info").textContent = "Off";
  el("notice").textContent = notice || (s.audioQueue.length
    ? "Session stopped. The buffered microphone audio was not delivered."
    : "Session stopped. Benchmark export is available.");
  status(notice ? "Disconnected" : "Offline", notice ? "error" : "idle");
  indicator("listening", false);
  indicator("speaking", false);
  benchmark.endedAt = new Date().toISOString();
}

async function start() {
  if (session || !config?.configured) return;
  const s = {
    noise: 0.004, voiced: 0, quiet: 0, localSpeaking: false, providerSpeaking: false,
    packets: 0, voiceHistory: [], timings: new Map(), cut: new Map(),
    audioQueue: [], sent: 0, acknowledged: 0,
    playbackTail: 0, echoFloor: 0,
    deferredAudio: [], deferredBytes: 0,
  };
  session = s;
  benchmark = {
    schemaVersion: 2, mode: config.mode, provider: config.provider, model: config.model,
    startedAt: new Date().toISOString(), turns: {}, interruptions: {}, frames: {}, modelFrames: 0,
    playback_events: [],
  };
  el("transcript").replaceChildren();
  const empty = document.createElement("p");
  empty.className = "empty";
  empty.textContent = config.mode === "mock" ? "Mock mode plays a test tone and generates no transcript." : "Transcripts appear here as you speak.";
  el("transcript").append(empty);
  statsView({ captured: 0, accepted: 0, rejected: 0 });
  for (const id of ["ttfab", "local", "upstream"]) showMs(id);
  el("start").disabled = true;
  el("stop").disabled = false;
  el("microphone-device").disabled = true;
  el("export").disabled = false;
  status("Connecting", "pending");
  el("notice").textContent = "Requesting microphone and camera access…";
  try {
    if (!navigator.mediaDevices?.getUserMedia || !window.AudioContext) {
      throw new Error("Media capture requires localhost or HTTPS and a browser with AudioWorklet.");
    }
    s.context = new AudioContext({ latencyHint: "interactive" });
    await s.context.resume();
    if (session !== s) return;
    const deviceId = el("microphone-device").value;
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true,
        ...(deviceId && { deviceId: { exact: deviceId } }) },
      video: { width: { ideal: 1280 }, height: { ideal: 720 }, frameRate: { ideal: 24, max: 30 } },
    });
    if (session !== s) {
      stream.getTracks().forEach(track => track.stop());
      return;
    }
    s.stream = stream;
    const mic = stream.getAudioTracks()[0];
    const micSettings = mic.getSettings();
    s.micLabel = mic.label || "Selected microphone";
    s.mic = mic;
    s.targetRate = config.provider === "gemini" ? 16000 : 24000;
    benchmark.capture = { context_rate_hz: s.context.sampleRate, packet_rate_hz: s.targetRate,
      device_rate_hz: micSettings.sampleRate ?? null, echo_cancellation: micSettings.echoCancellation ?? null,
      noise_suppression: micSettings.noiseSuppression ?? null, auto_gain_control: micSettings.autoGainControl ?? null,
      packets: 0, near_clip_packets: 0, peak: 0, playback_packets: 0, playback_rms_peak: 0, echo_rejected_packets: 0 };
    el("microphone-info").title = [
      ["Echo cancellation", micSettings.echoCancellation], ["Noise suppression", micSettings.noiseSuppression],
      ["Automatic gain", micSettings.autoGainControl],
    ].map(([name, value]) => name + " " + (value === undefined ? "unreported" : value ? "on" : "off")).join(" · ");
    const devices = await navigator.mediaDevices.enumerateDevices().catch(() => []);
    if (session !== s) return;
    const selector = el("microphone-device");
    selector.replaceChildren(new Option("System default", ""));
    for (const device of devices.filter(entry => entry.kind === "audioinput" && entry.deviceId && entry.deviceId !== "default")) {
      selector.add(new Option(device.label || "Microphone", device.deviceId));
    }
    if (deviceId && [...selector.options].some(option => option.value === deviceId)) selector.value = deviceId;
    for (const track of stream.getTracks()) track.addEventListener("ended", () => {
      if (session === s) stop("The " + track.kind + " track stopped. Start a new session to reconnect.");
    });
    preview.srcObject = stream;
    await preview.play();
    if (session !== s) return;
    el("placeholder").hidden = true;
    el("camera-state").textContent = "Live";
    await s.context.audioWorklet.addModule("/capture.js");
    if (session !== s) return;
    s.source = s.context.createMediaStreamSource(stream);
    s.node = new AudioWorkletNode(s.context, "pcm24-capture", {
      numberOfInputs: 2, channelCount: 1, channelCountMode: "explicit",
      processorOptions: { targetRate: s.targetRate },
    });
    s.playbackBus = s.context.createGain();
    s.playbackBus.connect(s.context.destination);
    s.playbackBus.connect(s.node, 0, 1);
    const mute = s.context.createGain();
    mute.gain.value = 0;
    s.source.connect(s.node).connect(mute).connect(s.context.destination);
    s.node.port.onmessage = ({ data }) => {
      if (session !== s) return;
      updateMicrophone(s, data);
      if (!s.ready) return;
      onPacket(s, data);
    };
    const scheme = location.protocol === "https:" ? "wss:" : "ws:";
    s.socket = new WebSocket(scheme + "//" + location.host + "/ws");
    s.socket.onmessage = ({ data }) => {
      if (session !== s) return;
      try {
        receive(s, JSON.parse(data));
      } catch (error) {
        stop("Media processing stopped. " + error.message);
      }
    };
    s.socket.onclose = () => { if (session === s) stop("Connection closed. Start a new session to reconnect."); };
    s.socket.onerror = () => { if (session === s) stop("WebSocket connection failed."); };
    s.openTimeout = setTimeout(() => {
      if (session === s && !s.ready) stop("The provider did not finish connecting. Retry the session.");
    }, 20000);
    el("notice").textContent = "Opening the Realtime session…";
  } catch (error) {
    if (session === s) stop(error.message);
  }
}

function updateMicrophone(s, packet) {
  const capture = benchmark.capture;
  capture.packets++;
  capture.peak = Math.max(capture.peak, packet.peak);
  if (packet.peak >= 0.99) capture.near_clip_packets++;
  if (capture.packets % 5 !== 0) return;
  const db = Math.max(-60, 20 * Math.log10(packet.rms));
  el("microphone-level").value = (db + 60) / 60;
  el("microphone-info").textContent = s.micLabel + " · " + s.context.sampleRate + " Hz → "
    + s.targetRate + " Hz · " + Math.round(db) + " dBFS"
    + (s.mic.muted ? " · Device muted" : packet.peak >= 0.99 ? " · Near clipping" : "")
    + (capture.echo_cancellation === false ? " · Echo cancellation off" : "");
}

function pumpAudio(s) {
  if (s.socket.readyState !== WebSocket.OPEN) return;
  while (s.audioQueue.length && s.sent - s.acknowledged < s.audioWindow) {
    s.socket.send(s.audioQueue.shift());
    s.sent++;
  }
  benchmark.capture.sent_packets = s.sent;
  benchmark.capture.acknowledged_packets = s.acknowledged;
  if (s.audioQueue.length >= 25 && !s.backedUp) {
    s.backedUp = true;
    el("notice").textContent = "Provider is slow. Microphone audio is being buffered in order.";
  } else if (!s.audioQueue.length && s.backedUp) {
    s.backedUp = false;
    el("notice").textContent = "Microphone stream has caught up.";
  }
}

function onPacket(s, packet) {
  if (s.socket.readyState !== WebSocket.OPEN) return;
  const now = performance.now();
  const capturedAt = now + (packet.time - s.context.currentTime) * 1000;
  s.lastPacketAt = capturedAt;
  const audioMs = ++s.packets * 20;
  if (s.lastSequence !== undefined && packet.sequence !== s.lastSequence + 1) {
    stop("The microphone capture sequence has a gap. Retry after bringing this tab to the foreground.");
    return;
  }
  s.lastSequence = packet.sequence;
  const playing = !!s.playback?.sources.size || now < s.playbackTail;
  const echo = playing && packet.echo >= 0.58;
  if (playing) {
    benchmark.capture.playback_packets++;
    benchmark.capture.playback_rms_peak = Math.max(benchmark.capture.playback_rms_peak, packet.rms);
    if (echo) {
      benchmark.capture.echo_rejected_packets++;
      s.echoFloor = 0.85 * s.echoFloor + 0.15 * packet.rms;
    } else {
      s.echoFloor *= 0.97;
    }
  }
  const voice = !echo && packet.rms > (playing
    ? Math.max(0.017, s.noise * 4, s.echoFloor * 1.35)
    : Math.max(0.009, s.noise * 3));
  if (voice) {
    if (!s.voiced) s.onset = capturedAt - 20;
    s.voiced++;
    s.quiet = 0;
    s.voiceHistory.push({ audioMs, capturedAt, handlingMs: Math.max(0, now - capturedAt) });
    if (s.voiced >= (playing ? 4 : 5)) {
      s.localSpeaking = true;
      if (playing) interrupt(s, "local_vad", s.onset);
    }
  } else {
    s.voiced = 0;
    if (!playing) s.noise = 0.98 * s.noise + 0.02 * packet.rms;
    if (++s.quiet === 12) {
      s.localSpeaking = false;
      const previous = s.voiceHistory.at(-1);
      if (previous) previous.localVadMs = now - previous.capturedAt;
    }
  }
  if (s.voiceHistory[0]?.audioMs < audioMs - 8000) {
    s.voiceHistory = s.voiceHistory.filter(entry => entry.audioMs >= audioMs - 8000);
  }
  indicator("listening", s.localSpeaking || s.providerSpeaking);
  if (s.audioQueue.length >= limits.capturePackets) {
    stop("The provider stalled for about 12 seconds of microphone audio. Capture stopped; the unsent speech was not delivered.");
    return;
  }
  if (s.speechGate) {
    const flagged = new Uint8Array(packet.pcm.byteLength + 1);
    flagged[0] = (playing ? 1 : 0) | (voice ? 2 : 0) | (echo ? 4 : 0);
    flagged.set(new Uint8Array(packet.pcm), 1);
    s.audioQueue.push(flagged);
  } else {
    s.audioQueue.push(packet.pcm);
  }
  pumpAudio(s);
}

function outputTime(context, at) {
  const stamp = context.getOutputTimestamp?.();
  if (stamp?.performanceTime > 0) return stamp.performanceTime + (at - stamp.contextTime) * 1000;
  return performance.now() + (at - context.currentTime + (context.outputLatency || context.baseLatency || 0)) * 1000;
}

function interrupt(s, detector, onset) {
  const p = s.playback;
  if (!p || (!p.sources.size && !p.generating)) return;
  const at = s.context.currentTime;
  const estimatedCutoff = outputTime(s.context, at);
  const now = performance.now();
  let played = p.completed;
  for (const [source, segment] of p.sources) {
    played += Math.max(0, Math.min(segment.duration, (now - segment.audibleAt) / 1000));
    if (!segment.ended) source.stop(at);
    clearTimeout(segment.timer);
  }
  p.sources.clear();
  p.gain.disconnect();
  s.playback = null;
  s.playbackTail = now + 250;
  for (const queued of s.deferredAudio) remember(s.cut, queued.event.response_id, true, 64);
  s.deferredAudio.length = 0;
  s.deferredBytes = 0;
  remember(s.cut, p.id, true, 64);
  indicator("speaking", false);
  const row = [...el("transcript").children].find(entry => entry.dataset.response === p.id &&
    entry.querySelector("strong")?.textContent === "Agent");
  if (row && played > 0 && detector !== "playback_overflow") {
    const label = document.createElement("small");
    label.className = "message-status";
    label.textContent = "Playback interrupted";
    row.append(label);
  }
  if (benchmark.playback_events.length < limits.turns) {
    benchmark.playback_events.push({ response_id: p.id, reason: detector, played_ms: Math.floor(played * 1000) });
  }
  const barge = { type: "barge", response_id: p.id, item_id: p.item, played_ms: Math.floor(played * 1000), reason: detector };
  if (detector === "playback_overflow") {
    s.socket.send(JSON.stringify(barge));
    el("notice").textContent = "An unusually long reply exceeded the playback buffer. You can ask again.";
    return;
  }
  if (played === 0) return;
  const localStop = performance.now();
  const result = benchmark.interruptions[p.id] ||= {};
  result.detector = detector;
  result.local_stop_ms = Math.max(0, localStop - onset);
  result.local_estimated_audible_stop_ms = Math.max(0, estimatedCutoff - onset, localStop - onset);
  result.played_ms = Math.floor(played * 1000);
  showMs("local", result.local_estimated_audible_stop_ms);
  showMs("upstream");
  s.socket.send(JSON.stringify(barge));
}

function providerTargetsPlayback(s, responseId) {
  return s.providerSpeaking && (s.providerInterruptId === undefined ||
    s.providerInterruptId === responseId);
}

function play(s, event, received) {
  if (s.cut.has(event.response_id)) return;
  let p = s.playback;
  if (p && p.id !== event.response_id) {
    deferPlayback(s, event, received);
    return;
  }
  if (!p) {
    const gain = s.context.createGain();
    gain.connect(s.playbackBus);
    p = { id: event.response_id, item: event.item_id, gain, sources: new Map(),
      cursor: 0, completed: 0, generating: true };
    s.playback = p;
  }
  if (providerTargetsPlayback(s, p.id)) {
    interrupt(s, "server_vad_notification", s.providerOnset);
    return;
  }
  const raw = Uint8Array.fromBase64
    ? Uint8Array.fromBase64(event.delta)
    : Uint8Array.from(atob(event.delta), char => char.charCodeAt(0));
  if (!raw.length || raw.length % 2) throw new Error("Invalid model PCM chunk.");
  const audio = s.context.createBuffer(1, raw.length / 2, 24000);
  const pcm = new DataView(raw.buffer);
  const samples = audio.getChannelData(0);
  for (let i = 0; i < samples.length; i++) samples[i] = pcm.getInt16(i * 2, true) / 32768;
  if (p.cursor - s.context.currentTime > limits.playbackSeconds) {
    interrupt(s, "playback_overflow", received);
    return;
  }
  const at = Math.max(p.cursor, s.context.currentTime + 0.018);
  const source = s.context.createBufferSource();
  source.buffer = audio;
  source.connect(p.gain);
  source.start(at);
  const audibleAt = outputTime(s.context, at);
  p.cursor = at + audio.duration;
  s.playbackTail = Math.max(s.playbackTail, audibleAt + audio.duration * 1000 + 180);
  const segment = { duration: audio.duration, audibleAt, ended: false };
  p.sources.set(source, segment);
  source.onended = () => {
    source.disconnect();
    if (!p.sources.has(source)) return;
    segment.ended = true;
    segment.timer = setTimeout(() => {
      if (p.sources.delete(source)) p.completed += audio.duration;
      if (s.playback === p && !p.sources.size && !p.generating) finishPlayback(s, p);
    }, Math.max(0, audibleAt + audio.duration * 1000 - performance.now()));
  };
  indicator("speaking", true);
  el("speaking").textContent = "Agent speaking";
  if (!p.measured && event.turn_id) {
    p.measured = true;
    const timing = s.timings.get(event.turn_id);
    const result = { response_id: p.id, inference_ms: event.inference_ms ?? null,
      dispatch_ms: event.dispatch_ms ?? null, playback_ms: Math.max(0, audibleAt - received) };
    if (timing?.speechEnd != null && received >= timing.speechEnd && timing.detectedAt >= timing.speechEnd) {
      result.ttfab_ms = received - timing.speechEnd;
      result.vad_ms = Math.max(0, timing.detectedAt - timing.speechEnd);
      result.speech_end_source = timing.source;
      result.estimated_speech_end_session_ms = timing.speechEnd - s.started;
      result.capture_packet_ms = 20;
      result.capture_delivery_ms = timing.voice?.handlingMs ?? null;
      result.local_vad_ms = timing.voice?.localVadMs ?? null;
      for (const key of ["server_vad_audio_ms", "endpoint_audio_queue_ms",
        "endpoint_audio_processing_ms", "activity_end_send_ms", "speech_end_audio_offset_ms"]) {
        result[key] = event[key] ?? null;
      }
      if (s.clock && Number.isFinite(event.backend_send_ms)) {
        result.backend_to_browser_ms = Math.max(0, received - event.backend_send_ms + s.clock.offset);
        result.backend_audio_delivery_ms = event.backend_send_ms - event.provider_first_ms;
        result.capture_to_backend_ms = Math.max(0, event.speech_end_ingress_ms - s.clock.offset - timing.speechEnd);
        result.clock_rtt_ms = s.clock.rtt;
      }
      showMs("ttfab", result.ttfab_ms);
    } else {
      result.ttfab_ms = result.vad_ms = null;
      showMs("ttfab");
    }
    if (Object.keys(benchmark.turns).length < limits.turns) benchmark.turns[event.turn_id] = result;
  }
}

function finishPlayback(s, p) {
  p.gain.disconnect();
  s.playback = null;
  indicator("speaking", false);
  flushDeferred(s);
}

function deferPlayback(s, event, received) {
  const size = event.delta?.length || 0;
  if (s.deferredAudio.length >= 1500 || s.deferredBytes + size > limits.playbackSeconds * 64000) {
    remember(s.cut, event.response_id, true, 64);
    el("notice").textContent = "A queued reply exceeded the playback buffer. Ask again after playback.";
    return;
  }
  s.deferredBytes += size;
  s.deferredAudio.push({ event, received, size });
}

function flushDeferred(s) {
  while (s.deferredAudio.length && (!s.playback ||
      s.playback.id === s.deferredAudio[0].event.response_id)) {
    const { event, received, size } = s.deferredAudio.shift();
    s.deferredBytes -= size;
    if (!s.cut.has(event.response_id)) receive(s, event, received);
  }
}

function receive(s, event, now = performance.now()) {
  switch (event.type) {
    case "ready":
      clearTimeout(s.openTimeout);
      s.ready = true;
      s.audioWindow = event.audio_window;
      s.speechGate = event.speech_gate === true;
      s.socket.send(JSON.stringify({ type: "flow_control" }));
      s.started = now;
      s.socket.send(JSON.stringify({ type: "clock", client_ms: now }));
      benchmark.mode = event.mode;
      benchmark.provider = event.provider;
      benchmark.model = event.model;
      if (event.vad_mode) {
        benchmark.config = { vad_mode: event.vad_mode, silence_ms: event.silence_ms, chunk_ms: event.chunk_ms };
      }
      showProvider(event);
      s.vision = new Vision(preview, s.socket, stats => {
        benchmark.frames = stats;
        statsView(stats);
      }, () => !s.audioQueue.length && s.sent - s.acknowledged < 12);
      status("Connected", "active");
      el("notice").textContent = event.mode === "mock" ? "Development mode · Test tones only" : "Microphone and camera are live.";
      break;
    case "audio_ack":
      s.acknowledged = Math.min(s.sent, Math.max(s.acknowledged, event.packets));
      pumpAudio(s);
      break;
    case "clock": {
      const rtt = now - event.client_ms;
      if (!s.clock || rtt < s.clock.rtt) {
        s.clock = { rtt, offset: event.server_ms - (now + event.client_ms) / 2 };
      }
      if ((s.clockSamples = (s.clockSamples || 0) + 1) < 4) {
        s.socket.send(JSON.stringify({ type: "clock", client_ms: performance.now() }));
      }
      break;
    }
    case "speech_started":
      s.providerSpeaking = true;
      s.providerOnset = now;
      s.providerInterruptId = event.interrupted_response_id;
      indicator("listening", true);
      if (s.playback && providerTargetsPlayback(s, s.playback.id)) {
        interrupt(s, "server_vad_notification", now);
      }
      break;
    case "speech_stopped": {
      s.providerSpeaking = false;
      s.providerInterruptId = undefined;
      indicator("listening", s.localSpeaking);
      const end = event.audio_end_ms - event.silence_ms;
      const voice = s.voiceHistory.findLast(entry => entry.audioMs <= end + 40 && entry.audioMs >= end - 400);
      const speechEnd = voice?.capturedAt ?? (s.packets * 20 >= end && end >= 0 && s.lastPacketAt != null
        ? s.lastPacketAt - (s.packets * 20 - end) : null);
      remember(s.timings, event.item_id, {
        detectedAt: now, speechEnd, voice, source: voice ? "local_voiced_packet" : "server_audio_offset",
      }, 64);
      el("speaking").textContent = "Agent thinking";
      break;
    }
    case "audio":
      play(s, event, now);
      break;
    case "response_done":
      if (s.playback && s.playback.id !== event.response_id &&
          s.deferredAudio.some(queued => queued.event.response_id === event.response_id)) {
        deferPlayback(s, event, now);
        break;
      }
      el("speaking").textContent = "Agent speaking";
      if (s.playback?.id === event.response_id) {
        s.playback.generating = false;
        if (!s.playback.sources.size) finishPlayback(s, s.playback);
      }
      if (event.status === "completed" && s.playback?.id !== event.response_id &&
          !Object.values(benchmark.turns).some(turn => turn.response_id === event.response_id)) {
        el("notice").textContent = "The provider finished this turn without a spoken reply. Try asking again.";
      } else if (!["completed", "cancelled", "superseded"].includes(event.status)) {
        el("notice").textContent = "Realtime response ended with status " + event.status + ".";
      }
      break;
    case "cancelled": {
      const result = benchmark.interruptions[event.response_id];
      if (!result) break;
      result.upstream_ms = event.upstream_ms;
      result.upstream_ack_ms = event.upstream_ack_ms;
      showMs("upstream", result.upstream_ms);
      break;
    }
    case "interrupted":
      if (s.playback?.id === event.response_id) {
        interrupt(s, "upstream_notification", now);
      }
      remember(s.cut, event.response_id, true, 64);
      break;
    case "visual_context":
      benchmark.modelFrames += event.frames;
      break;
    case "transcript":
      transcript(event, s.cut);
      break;
    case "warning":
      el("notice").textContent = event.message;
      break;
    case "fatal":
      stop(event.message);
      break;
  }
}

function summary(rows, key) {
  const values = rows.map(row => row[key]).filter(Number.isFinite).sort((a, b) => a - b);
  const count = values.length;
  if (!count) return { count, mean: null, median: null, p95: null };
  return {
    count, mean: values.reduce((sum, value) => sum + value, 0) / count,
    min: values[0], max: values.at(-1),
    median: (values[Math.floor((count - 1) / 2)] + values[Math.floor(count / 2)]) / 2,
    p95: values[Math.ceil(count * 0.95) - 1],
  };
}

function exportBenchmark() {
  const turns = Object.values(benchmark.turns);
  const interruptions = Object.values(benchmark.interruptions);
  const frameStats = benchmark.frames;
  const reduction = (observed, baseline) => baseline ? 100 * (1 - observed / baseline) : null;
  const latency = {};
  for (const key of ["ttfab_ms", "vad_ms", "inference_ms", "dispatch_ms", "playback_ms",
    "capture_delivery_ms", "capture_to_backend_ms", "local_vad_ms", "server_vad_audio_ms",
    "endpoint_audio_queue_ms", "endpoint_audio_processing_ms", "activity_end_send_ms",
    "backend_audio_delivery_ms", "backend_to_browser_ms", "clock_rtt_ms"]) latency[key] = summary(turns, key);
  const ttfab = turns.filter(turn => Number.isFinite(turn.ttfab_ms));
  latency.ttfab_ms.below_500_pct = ttfab.length ? 100 * ttfab.filter(turn => turn.ttfab_ms < 500).length / ttfab.length : null;
  for (const key of ["local_stop_ms", "local_estimated_audible_stop_ms", "upstream_ms", "upstream_ack_ms"]) latency[key] = summary(interruptions, key);
  const data = {
    ...benchmark, exportedAt: new Date().toISOString(), latency,
    savings: {
      frame_reduction_pct: reduction(frameStats.accepted, frameStats.captured),
      browser_visual_payload_vs_rgb_pct: reduction(frameStats.wireBytes, frameStats.baselineRawBytes),
      browser_pixel_work_proxy_pct: reduction(frameStats.encodedPixels + frameStats.probePixels, frameStats.baselinePixels),
      model_frames_vs_all_samples_pct: reduction(benchmark.modelFrames, frameStats.captured),
    },
  };
  const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = "realtime-benchmark-" + benchmark.provider + "-" + new Date().toISOString().replaceAll(":", "-") + ".json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

el("start").addEventListener("click", start);
el("stop").addEventListener("click", () => stop());
el("export").addEventListener("click", exportBenchmark);
window.addEventListener("pagehide", () => stop());
function showProvider(settings) {
  el("mode").textContent = settings.mode === "mock" ? "MOCK · Development only"
    : settings.provider.toUpperCase() + " LIVE · " + settings.model;
}

fetch("/api/config").then(response => {
  if (!response.ok) throw new Error("Configuration could not be loaded.");
  return response.json();
}).then(settings => {
  config = settings;
  showProvider(config);
  el("start").disabled = !config.configured;
  if (!config.configured) el("notice").textContent = config.provider === "gemini"
    ? "Set GEMINI_API_KEY and a supported GEMINI_MODEL in .env, then restart."
    : "Check AI_PROVIDER and OPENAI_API_KEY in .env, then restart.";
}).catch(error => { el("notice").textContent = error.message; });
