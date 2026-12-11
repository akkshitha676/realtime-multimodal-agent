# Real-Time Multimodal Voice Agent

A browser voice assistant that streams microphone audio, uses recent webcam frames to answer visual questions, and speaks streamed replies. FastAPI keeps the Gemini API key server-side and relays media and events to Gemini Live. The submission uses the Gemini Developer API free tier.

## Features

- Continuous microphone and webcam capture, a microphone selector and level meter, and browser-reported device settings.
- Direct 16 kHz mono PCM16 capture for Gemini and native 24 kHz playback.
- Grayscale scene-change detection, periodic visual refresh, and bounded JPEG context.
- Spoken follow-ups, live transcripts, and local and upstream interruption handling.
- Exportable latency and frame metrics, ordered audio backpressure, and a clearly labeled offline mock.

## Architecture

![Browser, FastAPI, and Gemini Live architecture](docs/architecture.svg)

The browser sends audio continuously and selected webcam frames opportunistically. The FastAPI relay owns the Gemini session, bounds media and control queues, and applies speech activity boundaries. Gemini receives audio and recent JPEGs and returns native audio and transcript events. Browser playback can stop independently of cloud cancellation. See [REPORT.pdf](REPORT.pdf) for the engineering report and [REPORT.md](REPORT.md) for the editable source.

## Requirements

- Python 3.11 or later. The Dockerfile uses Python 3.12.
- Recent Chrome or Edge with AudioWorklet support.
- A microphone and webcam for the live demo. Tests can use synthetic media.
- Network access to Gemini for live mode and your own free-tier Google AI Studio API key.

## Windows setup

In PowerShell, open the project directory and run:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
```

If PowerShell blocks activation, use `.\.venv\Scripts\python.exe` in place of `python` for the remaining commands. This workflow uses `python -m pip`.

Create an API key in your own free-tier project in [Google AI Studio](https://aistudio.google.com/api-keys). Use a project without paid billing. Set `GEMINI_API_KEY` in `.env` and keep `AI_PROVIDER=gemini`. If no key is available, explicitly set `AI_PROVIDER=mock` to test the local pipeline. A live failure does not switch to mock. [Gemini pricing and free-tier eligibility](https://ai.google.dev/gemini-api/docs/pricing)

## Launch

```powershell
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --ws-max-size 262144 --ws-max-queue 16 --log-level info
```

Open `http://127.0.0.1:8000`, select **Start session**, and grant both media permissions. Say “Hello,” hold an object in the camera view, and ask what you are holding. Ask for a longer response and then interrupt it with a new request. **Stop session** releases both devices. Hard-refresh the page after updating frontend code or the AudioWorklet.

## Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `AI_PROVIDER` | `gemini` | Selects Gemini, explicit `mock`, or the optional `openai` adapter. |
| `GEMINI_API_KEY` | Empty | Required in live Gemini mode. Server-side only. |
| `GEMINI_MODEL` | `gemini-3.8-live` | Requested Gemini Live model. The app reports the actual connected model. Documented free-tier Live alternatives are allowlisted. |
| `GEMINI_SILENCE_MS` | `500` | Manual speech-end silence threshold. Runtime values below 400 ms are clamped to 400 ms. |
| `GEMINI_CHUNK_MS` | `20` | 20 or 40 ms of upstream audio per send. The worklet still captures in 20 ms packets. |
| `OPENAI_API_KEY` | Empty | Optional legacy adapter only. Leave empty for the free-tier submission. |
| `OPENAI_REALTIME_MODEL` / `OPENAI_REALTIME_VOICE` | `gpt-realtime` / `marin` | Optional adapter settings. |

## Tests

```powershell
python -m unittest discover -s tests -v
python -m pip install playwright
python -m tests.browser_smoke
```

The browser smoke test uses installed Chrome, synthetic devices, and the mock transport. The live tests use the configured Gemini key and Windows speech synthesis. Run the short check or the reliability suite as quota permits.

```powershell
python -m tests.gemini_live --browser-export benchmarks/gemini-final-smoke.json --cycles 1
python -m tests.gemini_live --reliability --browser-export benchmarks/gemini-conversation-reliability.json
```

## Benchmarks and evidence

Start a live session, perform several turns, and select **Export benchmark JSON** after stopping. Export records provider, model, TTFAB and interruption samples, frame statistics, and available device settings. Run several trials and report sample counts. Local cutoff uses estimated Web Audio timing. Provider acknowledgement is separate and can be absent if generation has already finished while audio is still playing.

- [Live synthetic reliability export](benchmarks/gemini-conversation-reliability.json)
- [Matched SDK latency sweep](benchmarks/gemini-latency-sweep.json)
- [Separate mock baseline](benchmarks/mock-browser.json)
- [Physical-device observations and benchmark methodology](REPORT.md)

To re-run the controlled SDK sweep on Windows:

```powershell
python -m tests.gemini_latency --export benchmarks/gemini-latency-sweep.json
```

## Limitations

- The live runs did not reach 500 ms TTFAB. Turn detection, network transit, free-cloud inference, and browser scheduling contribute to the result.
- The author reported that the latest manual testing worked well. An earlier apparent interruption and resumption led to fixes for response-ID targeting and playback labels. No instrumented physical repeat of that event was collected.
- Inconsistent lighting, rapid motion, and small objects can reduce visual accuracy. Barge-in keeps the current conversation. A disconnect requires a fresh session.
- Gemini can acknowledge cancellation only while generation is active. Audio it already sent may remain in its conversation history after the browser cuts playback.
- Free-tier model access, quotas and session availability depend on the provider and project.

## Security and privacy

Keep `.env` private. The browser never receives the Gemini key. The default server binds to localhost. Use a trusted HTTPS deployment and add authentication and request quotas before exposing the relay to other users. The app streams microphone audio and selected camera frames to Google in live mode. Use agreed test material, avoid sensitive scenes, and review the [Gemini terms](https://ai.google.dev/gemini-api/terms) for free-tier data handling. Benchmark exports contain metrics rather than recorded audio, images, or transcripts.

## Docker

```powershell
docker build -t realtime-voice-agent .
docker run --rm --env-file .env -p 127.0.0.1:8000:8000 realtime-voice-agent
```

These commands match the supplied Dockerfile. Docker was unavailable in the verification environment, so the container build and run remain unverified.

To regenerate the PDF after editing the report, run `python -m pip install markdown playwright` followed by `python docs/render_report.py` with Chrome installed.
