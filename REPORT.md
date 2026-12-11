<div class="eyebrow">TOPCODER CHALLENGE · ENGINEERING REPORT</div>

# Real-Time Multimodal Voice Agent

<p class="subtitle">Browser speech, live visual context, and interruptible native audio</p>

**Submission build · 11 December 2026**

## 1. Executive summary

The application lets a user talk to an assistant that can inspect recent webcam frames and answer in streamed speech. A browser AudioWorklet handles microphone capture and sample-rate conversion. FastAPI relays audio, selected JPEGs, and control events to Gemini Live over a persistent, server-authenticated WebSocket.

| Evidence | Observed result |
| --- | --- |
| Physical webcam and microphone | The author reported successful speech recognition, identification of scissors, successful barge-in and reply recovery, and no session crash in the latest manual test. |
| Synthetic live reliability | Ten completed replies in one Chrome session. A 60-second silence-and-noise fixture produced zero turns. |
| Synthetic live interruption | A deliberate barge-in measured 132.7 ms estimated local audible cutoff and 65.9 ms provider acknowledgement in the reliability run. |
| First audio | Median 1,616.3 ms in the reliability run. None of its 11 samples fell below the 500 ms target. |

The author observed an earlier apparent 1–2 second interruption and reported that the latest manual testing worked well. The final patch addresses confirmed event and display issues. No instrumented physical repeat of the earlier pause was collected.

## 2. Problem and objectives

A voice agent needs to capture continuously, infer when a user has finished speaking, select useful visual context, start playback while generation is still running, and accept a new turn during playback. This submission prioritizes reliable turn boundaries, bounded resource use, and separately measured local and provider cancellation.

## 3. Technology stack

| Component | Technology |
| --- | --- |
| Browser | HTML, CSS, JavaScript, MediaDevices, Canvas, AudioWorklet and Web Audio |
| Application relay | Python, FastAPI, Uvicorn, asyncio and WebSockets |
| Native audio inference | Google Gen AI Python SDK and `gemini-3.8-live` on the free-tier project |
| Validation | unittest, Playwright and Chrome with synthesized speech and camera fixtures |

<div class="pagebreak"></div>

## 4. Architecture and end-to-end data flow

![Browser, FastAPI, and Gemini Live data flow](docs/architecture.svg)

The browser opens a same-origin WebSocket to FastAPI. Only FastAPI reads the Gemini key. Per-session workers handle browser ingress, browser egress, provider ingress, provider egress, and provider-progress monitoring. Browser playback and camera sampling remain separate from network acknowledgement handling.

1. The browser captures microphone and camera after permission. Audio packets carry PCM and playback-time speech evidence.
2. The relay processes audio in order, keeps replaceable visual slots, and signals manual activity to Gemini.
3. Gemini receives 16 kHz audio and selected JPEGs. It emits native speech, transcriptions, and state events.
4. The relay forwards PCM deltas immediately. Chrome schedules playback, renders transcripts, and exports measured timings and frame statistics.

## 5. Phase 1 · Streaming ingestion, VAD and audio processing

The AudioWorklet integrates input samples across output sample boundaries. Its phase and sample accumulator persist across render quanta, including fractional conversions such as 44.1 kHz to 16 kHz. It clips to the normalized sample range, serializes signed little-endian PCM16, and emits 20 ms mono packets. Gemini receives 320 samples per packet at 16 kHz. Returned PCM plays at 24 kHz. Mock and optional OpenAI capture remain at 24 kHz.

The browser requests echo cancellation, noise suppression, and automatic gain control. The meter shows the selected microphone and actual AudioContext rate. Diagnostics distinguish browser-reported settings from settings that are unavailable. A sequence check detects capture gaps.

The Gemini relay uses manual activity boundaries, 300 ms of pre-roll, and a 500 ms default speech-end interval. Sustained microphone evidence starts a turn. The delayed playback reference helps reject correlated echo and shares that evidence with the relay. Camera traffic alone never opens activity.

<div class="pagebreak"></div>

## 6. Phase 2 · Dynamic visual buffering

The browser samples up to eight webcam frames per second. It estimates scene change using a 48 × 27 grayscale preview and mean absolute difference against the last accepted image. A noise estimate adjusts the acceptance threshold. Larger changes permit earlier admission, and periodic refresh keeps steady scenes available. JPEG resolution and quality adapt to scene importance and a bounded message size.

FastAPI holds only the most recent scene and refresh slots. Gemini receives the newest eligible image, at most once per second during a user turn. Four-second freshness and within-turn duplicate checks limit old context. A later spoken question may reuse a fresh frame when an object stays still. Sending fewer frames limits visual input for token processing. The benchmark does not measure token savings.

| Reliability fixture frame data | Value |
| --- | ---: |
| Captured / admitted by browser | 1,155 / 71 |
| Captured samples rejected | 1,084 |
| Frame-count reduction | 93.9% |
| JPEGs forwarded to Gemini | 12 |
| Browser visual payload / uncompressed RGB reference | 370,608 B / 798,336,000 B |

The RGB reference is full-resolution RGB24 at the sampled cadence. It is an illustrative bandwidth baseline. It does not measure a continuously compressed live video stream, actual provider token use, or server compute cost.

## 7. Phase 3 · Native speech-to-speech inference

The relay keeps one Gemini Live session per browser conversation. Activity boundaries, 16 kHz audio, and selected JPEGs enter that session. Gemini generates speech and separate transcript events. The dashboard attaches timing and response IDs to the stream, schedules 24 kHz audio as it arrives, and distinguishes completed, cancelled, and superseded turns.

**Why native audio.** A sequential ASR → vision-language model → TTS design generally waits for a transcript, assembles a multimodal request, waits for text, then starts synthesis. Native Gemini Live keeps media, dialogue context, and cancellation on a single connection. It removes application-managed stage handoffs and gives the relay audio deltas and interruption events from the same session. It also preserves audio cues that transcript-only input would discard. The trade-off is less control over the provider's internal processing and timing.

**Where time is spent.** In the reliability run, median server VAD notification delay was 503.4 ms. Median delay from activity-end dispatch to first Gemini PCM at the relay was 1,074.3 ms. The latter includes the remote network and model service, which this application cannot tune directly. Per-stage medians need not add exactly to the end-to-end median.

<div class="pagebreak"></div>

## 8. Phase 4 · Barge-in and stale playback

![Barge-in splits local playback cutoff from provider acknowledgement](docs/barge-in.svg)

While playback is active, a higher speech threshold and four candidate packets help distinguish user speech from echo. Local playback stops independently of a provider acknowledgement. The relay sends `ActivityStart` to Gemini, which interrupts ongoing generation and can return `server_content.interrupted`. Response IDs suppress queued or late PCM from a cut response. A new response can play after the interruption.

The final patch ties a server speech-start interruption to the response ID it actually targets. The browser regression injects a speech-start notification for a different reply and stale PCM from an already cut reply. The transcript preserves the assistant text and labels playback only when audio had already played. These fixes address confirmed event-handling and display problems. They do not establish the cause of the original physical pause.

## 9. Event-driven architecture and stability

| Resource / boundary | Implemented control |
| --- | --- |
| Browser-to-relay audio | Cumulative acknowledgements limit the in-flight window to 16 packets. Under congestion, the browser retains audio in order. |
| Relay queues | 25 ingress audio packets, 96 regular outbound events, and separate 32-entry control queues. Queue writes await capacity. |
| Camera state | Two replaceable slots rather than an accumulating video queue. Visual sends yield when audio is queued. |
| Turn lifecycle | Explicit activity start/end, response IDs, terminal generation handling, and a provider-progress timeout. |
| Sustained failure | The dashboard distinguishes stop and disconnect. Retry opens a fresh conversation. |

Earlier builds could raise `QueueFull` from a nonblocking queue insertion or after unresolved turns accumulated. The relay now waits for capacity and bounds pending response metadata. A browser stall lasting about 12 seconds of captured audio stops capture with an explanation rather than silently dropping unsent speech. Diagnostics report traceback frames and state transitions without provider request payloads.

<div class="pagebreak"></div>

## 10. Benchmark methodology

**TTFAB** is browser receipt of first valid PCM minus estimated speech-end time. Speech end is derived from the latest eligible voiced worklet packet near the provider/relay stop offset, with an offset-based fallback. The metric includes endpointing, network, provider generation, and browser delivery. Audible playback is tracked separately. **Local cutoff** estimates when scheduled sound stops using the browser audio clock. **Upstream acknowledgement** measures the relay's activity-start dispatch to Gemini's interruption event while generation is active.

Medians and means use recorded samples. The p95 uses nearest rank. A one-sample interruption demonstration cannot establish distribution-level performance. Data is exported from the browser without audio, images, or transcript text.

### Synthetic live browser evidence · Gemini 3.8 Live

| Run | TTFAB n | Mean (ms) | Median (ms) | p95 (ms) | Local max (ms) | Upstream max (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Baseline](benchmarks/gemini-live-browser.json) | 2 | 1,438.2 | 1,438.2 | 1,596.5 | 91.9 | 64.6 |
| [Low-latency experiment](benchmarks/gemini-optimized-browser.json) | 10 | 1,884.8 | 1,422.3 | 3,182.2 | 92.1 | 102.1 |
| [Stability fixture](benchmarks/gemini-stability-browser.json) | 6 | 1,719.9 | 1,650.4 | 2,068.9 | 132.8 | 134.7 |
| [Reliability fixture](benchmarks/gemini-conversation-reliability.json) | 11 | 1,852.9 | 1,616.3 | 3,352.5 | 132.7 | 65.9 |

The browser runs used different session lengths or fixtures. The table presents each dataset separately. It does not establish a causal before-and-after improvement.

The [final live smoke run](benchmarks/gemini-final-smoke.json) recorded two first-audio samples with a 1,669.5 ms median and a 132.6 ms estimated local cutoff. The reply after interruption completed. The export contains no upstream acknowledgement sample, which can occur when provider generation has already finished while local audio is still playing.

All recorded local cutoffs and upstream acknowledgements in the Gemini 3.8 browser table were below 150 ms. These synthetic measurements do not establish a physical-device timing result or a guarantee across sessions.

### Matched baseline versus tuning · Direct SDK

| Same paced speech fixtures, Gemini 3.8 Live | Samples | Median (ms) | p95 (ms) |
| --- | ---: | ---: | ---: |
| Baseline, 180 ms manual silence and 20 ms upstream packets | 2 | 1,073.3 | 1,125.0 |
| Tuned experiment, 150 ms manual silence and 20 ms upstream packets | 2 | 957.0 | 962.9 |

This controlled [SDK sweep](benchmarks/gemini-latency-sweep.json) excluded Chrome playback and webcam input. The current build uses the conservative 500 ms VAD policy for reliability.

**Mock evidence.** The separate [mock export](benchmarks/mock-browser.json) recorded 264.1 ms median TTFAB across two synthetic turns. It checks the local pipeline with a tone and is excluded from live and physical performance conclusions.

<div class="pagebreak"></div>

## 11. Physical-device validation · Author observations

The latest manual test used the author's actual microphone, webcam, and free-tier Gemini connection. The application recognized “Hello, can you hear me?”, answered a question about AI, and correctly identified scissors held up to the camera. After “Stop stop stop. Just tell me a joke instead,” the agent changed direction and delivered the atoms joke. The author reported no session crashes.

An apparent 1–2 second interruption and resumption occurred during the earlier AI explanation. The author later reported that the application worked well in manual testing. There was no synchronized physical-device timing or cause trace.

## 12. Automated regression and evaluation criteria

The pre-submission audit reran all 16 Python tests and the mock Chrome regression successfully. The Python suite covers PCM, VAD, speech gating, backpressure, watchdogs, stale response state, and server-only credentials. Chrome verified resampling at 32, 44.1 and 48 kHz, stale audio handling, playback, and export. The prior live fixtures verified visual recognition, ten replies, feedback tolerance, and interruption recovery. The audit reused those live exports to preserve the demo quota.

| Challenge area | Weight | Verified implementation and evidence |
| --- | ---: | --- |
| Phase 1 · Streaming ingestion and VAD | 15 | `capture.js`, `dashboard.js`, `gemini.py`; continuous PCM, resampling, independent speech evidence, device meter, and cleanup |
| Phase 2 · Dynamic visual buffering | 15 | `vision.js`, `gemini.py`; scene scoring, bounded frames, freshness, refresh, computed frame and bandwidth statistics |
| Phase 3 · Streaming inference and TTFAB | 25 | `gemini.py`, `realtime.py`, `dashboard.js`; live streaming, camera reasoning, context recall and export. The 500 ms target was missed. |
| Phase 4 · Barge-in | 15 | `dashboard.js`, `gemini.py`; local cutoff, provider acknowledgement, stale PCM filtering, and live recovery. Physical-device timing remains unmeasured. |
| Architecture | 15 | `main.py`, `realtime.py`; asynchronous per-session relay with bounded priority queues and progress checks. Recovery from disconnection starts a fresh session. |
| Documentation and reproducibility | 15 | README, report source and PDF, diagrams, test fixtures, Dockerfile, sample configuration, and benchmark exports. Docker build and run remain unverified. |

Weights are the published evaluation categories supplied by the project owner. This review does not assign judge scores.

<div class="pagebreak"></div>

## 13. Limitations and next steps

- The app cannot guarantee latency under free-tier quota, service load, or changing network conditions. The next performance step is comparable repeat measurements and an acoustic loopback timing reference.
- Echo and ambient noise vary across rooms, headsets, and devices. The final patch prevents a wrong-response notification from cutting an unrelated reply. The earlier apparent self-interruption has no confirmed physical cause.
- Gemini retains output it already sent even if the browser never plays it. The API does not offer playback-position truncation. Reconnection starts a new provider conversation.
- JPEG-based visual context can miss small features or rapid movement. Medium media resolution and a fresh frame help, but the model can misidentify an object.
- The dashboard is intended for localhost or trusted HTTPS access. Live media is sent to Google when selected by the application. Review the provider's terms for free-tier data handling and give users notice before placing sensitive material in frame.

## 14. Installation and reproducibility

Use Windows PowerShell, Python 3.11 or later, a current Chrome or Edge, and a webcam and microphone. Create your own Gemini Developer API key in a free-tier Google AI Studio project. No personal key is distributed.

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 `
  --ws-max-size 262144 --ws-max-queue 16 --log-level info
```

Set `GEMINI_API_KEY` in `.env` and keep `AI_PROVIDER=gemini`. Open `http://127.0.0.1:8000`, permit media capture, and select **Start session**. Follow [README.md](README.md) for unit, mock browser, live, and benchmark commands. Docker was unavailable for the build and run check.

## 15. Conclusion

The submission implements continuous capture, adaptive visual buffering, native multimodal speech, and interruptible playback. Live and physical evidence demonstrates the workflow. Controlled benchmarks expose the endpointing and free-cloud latency trade-off, while the release preserves bounded buffers and honest timing measurements.

### Primary references and artifacts

[Gemini Live capabilities](https://ai.google.dev/gemini-api/docs/live-guide) · [Live WebSocket API reference](https://ai.google.dev/api/live) · [Gemini Developer API pricing](https://ai.google.dev/gemini-api/docs/pricing) · [Python SDK](https://github.com/googleapis/python-genai) · [Benchmark evidence directory](benchmarks/)
