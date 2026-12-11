"""Opt-in Gemini Live check through the actual application WebSocket (Windows)."""
import argparse
import asyncio
import logging
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path

import uvicorn
from websockets.asyncio.client import connect
import base64
import json

from app.main import settings
from app.gemini import gemini_client
from app.realtime import PACKET_BYTES, PACKET_MS


def make_speech(folder):
    script = """
Add-Type -AssemblyName System.Speech
$voice = New-Object System.Speech.Synthesis.SpeechSynthesizer
$format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(
    24000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
    [System.Speech.AudioFormat.AudioChannel]::Mono)
$questions = @(
    'Please say the number seven', 'What is two plus two?', 'Name one planet',
    'Say one word for the opposite of cold', 'How many days are in a week?',
    'Name one fruit', 'What is the color and shape of the object in the latest camera view?'
)
foreach ($turn in (1..12)) {
    $voice.SetOutputToWaveFile((Join-Path $env:REALTIME_TEST_FOLDER "$turn.wav"), $format)
    if ($turn -eq 1) { $voice.Speak('Please remember the word lantern') }
    elseif ($turn -eq 2) { $voice.Speak('What word did I ask you to remember?') }
    elseif ($turn -eq 3) { $voice.Speak('Please tell me a long and very detailed story about a lighthouse') }
    elseif ($turn -eq 4) { $voice.Speak('Please stop and tell me what color you see in the camera') }
    elseif ($turn -eq 5) { $voice.Speak('Hello') }
    else { $voice.Speak($questions[$turn-6]) }
    $voice.SetOutputToNull()
}
$voice.Dispose()
"""
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                   env={**os.environ, "REALTIME_TEST_FOLDER": folder}, check=True, capture_output=True)


async def turn(websocket, path):
    with wave.open(str(path), "rb") as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (24000, 1, 2)
        pcm = wav.readframes(wav.getnframes())
    pcm += bytes((-len(pcm)) % PACKET_BYTES + 45 * PACKET_BYTES)
    for start in range(0, len(pcm), PACKET_BYTES):
        await websocket.send(pcm[start:start + PACKET_BYTES])
        await asyncio.sleep(PACKET_MS / 1000)
    audio_bytes, transcript, input_text = 0, "", ""
    async with asyncio.timeout(20):
        while True:
            event = json.loads(await websocket.recv())
            if event["type"] == "audio":
                audio_bytes += len(base64.b64decode(event["delta"]))
            elif event["type"] == "transcript" and event["role"] == "assistant":
                transcript += event["text"]
            elif event["type"] == "transcript" and event["role"] == "user":
                input_text += event["text"]
            elif event["type"] == "fatal":
                raise RuntimeError(event["message"])
            elif event["type"] == "response_done":
                print("Turn status:", event["status"], "PCM bytes:", audio_bytes,
                      "assistant transcript chars:", len(transcript), flush=True)
                if event["status"] == "completed" and audio_bytes > 0:
                    return audio_bytes, transcript, input_text
                audio_bytes, transcript, input_text = 0, "", ""


async def verify(folder, consecutive=False):
    provider, _, key = settings()
    if provider != "gemini" or not key:
        raise RuntimeError("Configure AI_PROVIDER=gemini and GEMINI_API_KEY before this test.")
    try:
        async with gemini_client(key) as client:
            async with asyncio.timeout(10):
                pager = await client.models.list(config={"page_size": 100})
            print("Project model listing:", ", ".join(
                model.name for model in pager.page if model.name and
                ("-live" in model.name or "-native-audio" in model.name)
            ), flush=True)
    except Exception as exc:
        print("Model listing unavailable:", type(exc).__name__, flush=True)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config("app.main:app", log_level="critical",
                                               ws_max_size=262144, ws_max_queue=16))
        server_task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(8):
                while not server.started:
                    await asyncio.sleep(0.05)
            async with connect(f"ws://127.0.0.1:{port}/ws") as websocket:
                async with asyncio.timeout(55):
                    ready = json.loads(await websocket.recv())
                if ready["type"] != "ready":
                    raise RuntimeError(ready.get("message", "Live setup failed."))
                print("Connected model:", ready["model"], flush=True)
                greeting, _, heard = await turn(websocket, Path(folder) / "5.wav")
                print("Hello transcript verified:", "hello" in heard.casefold(), flush=True)
                assert greeting > 0 and "hello" in heard.casefold()
                first, _, _ = await turn(websocket, Path(folder) / "1.wav")
                second, answer, _ = await turn(websocket, Path(folder) / "2.wav")
                print(f"Generated PCM bytes by turn: {first}, {second}", flush=True)
                print("Context recall:", "lantern" in answer.casefold(), flush=True)
                assert "lantern" in answer.casefold()
                if consecutive:
                    for index, fixture in enumerate(range(6, 13), 4):
                        await turn(websocket, Path(folder) / f"{fixture}.wav")
                        print(f"Consecutive spoken reply {index}/10 completed.", flush=True)
        finally:
            server.should_exit = True
            await server_task


def verify_browser(folder, export, cycles=1, minimum_seconds=0, reliability=False):
    from playwright.sync_api import expect, sync_playwright
    from tests.browser_smoke import camera_fixture

    video_path = Path(folder) / "camera.y4m"
    camera_fixture(video_path)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config("app.main:app", log_level="critical"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 8
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.05)
            if not server.started:
                raise RuntimeError("Live browser-test server did not start.")
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="chrome", args=[
                    "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
                    f"--use-file-for-fake-video-capture={video_path}",
                ])
                page = browser.new_page(accept_downloads=True, permissions=["camera"])
                # Inject synthesized speech on demand while Chrome supplies the
                # camera track. The application uses its normal AudioWorklet.
                page.add_init_script("""
const originalCapture = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
const OriginalSocket = window.WebSocket;
window.liveFixtureEvents = [];
window.liveFixtureBarges = [];
window.WebSocket = class extends OriginalSocket {
  constructor(...args) {
    super(...args);
    this.addEventListener("message", ({data}) => {
      const event = JSON.parse(data);
      const {type, response_id, status, role, text} = event;
      window.liveFixtureEvents.push({type, response_id, status, role, text,
        bytes: type === "audio" ? atob(event.delta).length : 0});
    });
  }
  send(data) {
    if (typeof data === "string") {
      const event = JSON.parse(data);
      if (event.type === "barge") window.liveFixtureBarges.push(event);
    }
    return super.send(data);
  }
};
navigator.mediaDevices.getUserMedia = async ({video}) => {
  const context = new AudioContext();
  await context.resume();
  const output = context.createMediaStreamDestination();
  let camera;
  if (window.fixtureReliability) {
    const canvas = document.createElement("canvas");
    canvas.width = 640;
    canvas.height = 360;
    const ctx = canvas.getContext("2d");
    window.fixtureObject = "blue";
    window.fixturePaint = () => {
      ctx.fillStyle = "#ffffff";
      ctx.fillRect(0, 0, 640, 360);
      ctx.fillStyle = window.fixtureObject === "blue" ? "#2244ff" : "#e51422";
      if (window.fixtureObject === "blue") {
        ctx.beginPath();
        ctx.arc(320, 180, 105, 0, Math.PI * 2);
        ctx.fill();
      } else {
        ctx.fillRect(215, 75, 210, 210);
      }
    };
    window.fixturePaint();
    camera = canvas.captureStream(8);
    const cameraTimer = setInterval(() => {
      if (camera.getVideoTracks()[0].readyState === "ended") clearInterval(cameraTimer);
      else window.fixturePaint();
    }, 125);
    const start = AudioBufferSourceNode.prototype.start;
    AudioBufferSourceNode.prototype.start = function (at, ...args) {
      if (window.fixtureFeedback && this.context !== context && this.buffer &&
          output.stream.getAudioTracks()[0].readyState === "live") {
        const echo = context.createBufferSource();
        const gain = context.createGain();
        echo.buffer = this.buffer;
        gain.gain.value = 0.19;
        echo.connect(gain).connect(output);
        start.call(echo, context.currentTime + Math.max(0, (at || 0) - this.context.currentTime) + 0.065);
      }
      return start.call(this, at, ...args);
    };
    window.fixtureNoise = () => {
      const samples = context.createBuffer(1, context.sampleRate * 65, context.sampleRate);
      const mono = samples.getChannelData(0);
      let seed = 12345;
      for (let i = 0; i < mono.length; i++) {
        seed = (1664525 * seed + 1013904223) >>> 0;
        mono[i] = (seed / 4294967296 * 2 - 1) * 0.003;
      }
      const noise = context.createBufferSource();
      noise.buffer = samples;
      noise.connect(output);
      start.call(noise);
    };
  } else {
    camera = await originalCapture({video});
  }
  window.playSpeech = async data => {
    const pcm = Uint8Array.from(atob(data), char => char.charCodeAt(0));
    const clip = await context.decodeAudioData(pcm.buffer);
    const source = context.createBufferSource();
    source.buffer = clip;
    source.connect(output);
    source.start();
  };
  return new MediaStream([...output.stream.getTracks(), ...camera.getVideoTracks()]);
};
""")
                page.goto(f"http://127.0.0.1:{port}")
                if reliability:
                    verify_reliability(page, folder, export, expect)
                    browser.close()
                    return
                page.get_by_role("button", name="Start session").click(timeout=8000)
                expect(page.locator("#connection")).to_have_text("Connected", timeout=30000)
                connected_at = time.monotonic()
                for cycle in range(1, cycles + 1):
                    offset = page.evaluate("window.liveFixtureEvents.length")
                    for turn_number in (3, 4):
                        speech = base64.b64encode((Path(folder) / f"{turn_number}.wav").read_bytes()).decode()
                        page.evaluate("data => window.playSpeech(data)", speech)
                        if turn_number == 3:
                            expect(page.locator("#speaking")).to_have_attribute("data-state", "active", timeout=20000)
                    page.wait_for_function("""offset => {
  const events = window.liveFixtureEvents.slice(offset);
  const old = events.find(event => event.type === "audio")?.response_id;
  return old && events.some(event => event.type === "response_done" &&
    event.response_id !== old && event.status === "completed") &&
    events.some(event => event.type === "audio" && event.response_id !== old);
}""", arg=offset, timeout=25000)
                    expect(page.locator("#speaking")).to_have_attribute("data-state", "idle", timeout=20000)
                    if cycle == 1:
                        expect(page.locator("#transcript .message").filter(
                            has_text=re.compile(r"Agent.*gr[ae]y", re.IGNORECASE | re.DOTALL)
                        ).last).to_be_visible(timeout=8000)
                    print(f"Completed live browser cycle {cycle}/{cycles}.", flush=True)
                if minimum_seconds:
                    remaining = max(0, minimum_seconds - (time.monotonic() - connected_at))
                    page.wait_for_timeout(remaining * 1000)
                    expect(page.locator("#connection")).to_have_text("Connected")
                page.get_by_role("button", name="Stop session").click()
                with page.expect_download() as download:
                    page.get_by_role("button", name="Export benchmark JSON").click()
                artifact = download.value.path().read_text(encoding="utf-8")
                result = json.loads(artifact)
                assert result["provider"] == "gemini" and result["mode"] == "live"
                export.parent.mkdir(parents=True, exist_ok=True)
                export.write_text(artifact, encoding="utf-8")
                print("Live browser samples:",
                      result["latency"]["ttfab_ms"]["count"], "TTFAB,",
                      result["latency"]["local_stop_ms"]["count"], "local cutoffs,",
                      result["latency"]["upstream_ms"]["count"], "upstream acknowledgements.", flush=True)
                assert result["latency"]["ttfab_ms"]["count"] >= 2 * cycles
                assert result["latency"]["local_stop_ms"]["count"] >= cycles
                # A reply can finish generation while its PCM is still playing.
                # Local barge-in then has no upstream generation to acknowledge.
                interrupted = page.evaluate("window.liveFixtureEvents.some(event => event.type === 'interrupted')")
                if interrupted:
                    assert result["latency"]["upstream_ms"]["count"] >= 1
                assert result["modelFrames"] >= 1
                assert result["capture"]["packets"] >= minimum_seconds * 48
                browser.close()
                print("Live Chrome audio, grayscale camera recognition, Gemini interruption and export passed.", flush=True)
        finally:
            server.should_exit = True
            thread.join(timeout=5)


def verify_reliability(page, folder, export, expect):
    page.evaluate("window.fixtureReliability = true")
    page.get_by_role("button", name="Start session").click(timeout=8000)
    expect(page.locator("#connection")).to_have_text("Connected", timeout=30000)
    page.evaluate("window.fixtureNoise()")
    page.wait_for_timeout(60000)
    expect(page.locator("#connection")).to_have_text("Connected")
    silence_events = page.evaluate("""window.liveFixtureEvents.filter(event =>
        ['speech_started', 'audio', 'response_done'].includes(event.type)).length""")
    assert silence_events == 0, "Background noise or camera produced a turn"
    print("60 seconds of camera and background noise produced zero turns.", flush=True)

    def speak(number):
        audio = base64.b64encode((Path(folder) / f"{number}.wav").read_bytes()).decode()
        page.evaluate("data => window.playSpeech(data)", audio)

    def current_events(offset):
        return page.evaluate("offset => window.liveFixtureEvents.slice(offset)", offset)

    def wait_response(offset, excluded=None):
        page.wait_for_function("""([offset, excluded]) => {
            const events = window.liveFixtureEvents.slice(offset);
            return events.some(event => event.type === "audio" && event.response_id !== excluded &&
                events.some(done => done.type === "response_done" && done.status === "completed" &&
                    done.response_id === event.response_id));
        }""", arg=[offset, excluded], timeout=26000)
        expect(page.locator("#speaking")).to_have_attribute("data-state", "idle", timeout=30000)
        return current_events(offset)

    page.evaluate("window.fixtureFeedback = true")
    offset = page.evaluate("window.liveFixtureEvents.length")
    speak(3)
    events = wait_response(offset)
    uninterrupted = sum(item["bytes"] for item in events) / 48000
    assert uninterrupted >= 4 and not any(item["type"] == "interrupted" for item in events)
    assert sum(item["type"] == "speech_started" for item in events) == 1
    assert page.evaluate("window.liveFixtureBarges.length") == 0
    print(f"Long response played {uninterrupted:.2f} seconds with simulated feedback and no interruption.", flush=True)

    offset = page.evaluate("window.liveFixtureEvents.length")
    speak(3)
    expect(page.locator("#speaking")).to_have_attribute("data-state", "active", timeout=22000)
    old = next(event["response_id"] for event in current_events(offset) if event["type"] == "audio")
    speak(4)
    page.wait_for_function("""id => window.liveFixtureBarges
        .some(event => event.response_id === id && event.reason === 'local_vad')""", arg=old, timeout=12000)
    events = wait_response(offset, old)
    assert len({event["response_id"] for event in events if event["type"] == "audio"}) >= 2
    upstream_ack = any(event["type"] == "interrupted" and event["response_id"] == old for event in events)
    print("Genuine speech interrupted playback and the next reply completed; provider acknowledgement:",
          upstream_ack, flush=True)
    page.evaluate("window.fixtureFeedback = false")

    for index, fixture in enumerate((12, 12, 6, 7, 8, 9, 10, 11), 1):
        if index <= 2:
            page.evaluate("(color) => {window.fixtureObject = color; window.fixturePaint();}",
                          "blue" if index == 1 else "red")
            page.wait_for_timeout(450)
        offset = page.evaluate("window.liveFixtureEvents.length")
        speak(fixture)
        events = wait_response(offset)
        if index <= 2:
            answer = " ".join(event["text"] for event in events if event["role"] == "assistant").casefold()
            expected = ("blue", "circle") if index == 1 else ("red", "square")
            assert all(word in answer for word in expected), "The model missed the changed visual object"
        print(f"Consecutive response {index + 2}/10 completed.", flush=True)

    page.get_by_role("button", name="Stop session").click()
    expect(page.locator("#connection")).to_have_text("Offline")
    with page.expect_download() as download:
        page.get_by_role("button", name="Export benchmark JSON").click()
    artifact = json.loads(download.value.path().read_text(encoding="utf-8"))
    artifact["reliability_fixture"] = {
        "initial_no_turn_seconds": 60, "silence_turns": silence_events,
        "uninterrupted_audio_seconds_with_feedback": uninterrupted,
        "completed_replies": 10, "visual_checks_passed": 2, "interrupted_then_recovered": True,
        "genuine_barge_provider_acknowledged": upstream_ack,
    }
    assert artifact["capture"]["echo_rejected_packets"] > 0
    for _ in range(2):
        page.get_by_role("button", name="Start session").click()
        expect(page.locator("#connection")).to_have_text("Connected", timeout=30000)
        page.get_by_role("button", name="Stop session").click()
        expect(page.locator("#connection")).to_have_text("Offline")
    artifact["reliability_fixture"]["repeated_start_stop_cycles"] = 2
    export.parent.mkdir(parents=True, exist_ok=True)
    export.write_text(json.dumps(artifact, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser()
    parser.add_argument("--browser-export", type=Path)
    parser.add_argument("--cycles", type=int, default=1)
    parser.add_argument("--minimum-seconds", type=int, default=0)
    parser.add_argument("--reliability", action="store_true")
    parser.add_argument("--consecutive", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        try:
            make_speech(folder)
            if args.browser_export:
                verify_browser(folder, args.browser_export, args.cycles, args.minimum_seconds, args.reliability)
            else:
                asyncio.run(verify(folder, args.consecutive))
        except Exception as exc:
            # Emit only app-authored error text and exception types.
            print("Live test failed:", type(exc).__name__)
            raise SystemExit(1)
