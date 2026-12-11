"""Optional headless Chrome smoke test. Uses synthetic media and mock transport."""
import argparse
import json
import math
import os
import re
import socket
import struct
import tempfile
import threading
import time
import wave
from pathlib import Path
from unittest.mock import patch

import uvicorn
from playwright.sync_api import expect, sync_playwright

MILLISECONDS = re.compile(r"^\d+ ms$")


def verify_resampling(page):
    results = page.evaluate("""
async () => {
  const results = [];
  for (const [rate, target] of [[44100, 16000], [48000, 16000], [32000, 24000]]) {
    const context = new OfflineAudioContext(1, rate / 5, rate);
    await context.audioWorklet.addModule("/capture.js");
    const worklet = new AudioWorkletNode(context, "pcm24-capture", {
      channelCount: 1, channelCountMode: "explicit", processorOptions: {targetRate: target}
    });
    const packets = [];
    worklet.port.onmessage = ({data}) => packets.push(data);
    const signal = context.createBuffer(2, rate / 5, rate);
    for (let i = 0; i < signal.length; i++) {
      const sample = Math.sin(2 * Math.PI * 440 * i / rate);
      signal.getChannelData(0)[i] = 0.4 * sample;
      signal.getChannelData(1)[i] = 0.2 * sample;
    }
    const source = context.createBufferSource();
    source.buffer = signal;
    source.connect(worklet).connect(context.destination);
    source.start();
    await context.startRendering();
    for (let i = 0; i < 30 && packets.length < 10; i++) await new Promise(resolve => setTimeout(resolve, 10));
    const pcm = packets.flatMap(({pcm}) => {
      const view = new DataView(pcm);
      return Array.from({length: pcm.byteLength / 2}, (_, i) => view.getInt16(i * 2, true));
    });
    const crossings = pcm.filter((sample, i) => sample > 0 && pcm[i - 1] <= 0).length;
    results.push({rate, target, count: packets.length, total: pcm.length, crossings,
      max: Math.max(...pcm), min: Math.min(...pcm),
      sequence: packets.every((packet, i) => packet.sequence === i + 1 && packet.pcm.byteLength === target / 25)});
  }
  return results;
}
""")
    for result in results:
        assert result["count"] == 10 and result["total"] == result["target"] // 5, result
        assert result["sequence"] and 87 <= result["crossings"] <= 89, result
        assert 9600 < result["max"] < 10000 and -10000 < result["min"] < -9600, result
    print("Chrome AudioWorklet verified at 32, 44.1 and 48 kHz.", flush=True)


def microphone_fixture(path):
    rate = 48000
    durations = [(1.1, False), (0.50, True), (0.90, False), (0.52, True), (4, False)]
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        for duration, voiced in durations:
            count = int(duration * rate)
            samples = [int(8000 * math.sin(2 * math.pi * 290 * i / rate)) if voiced else 0
                       for i in range(count)]
            wav.writeframes(struct.pack(f"<{count}h", *samples))


def camera_fixture(path):
    width, height = 320, 180
    chroma = bytes([128]) * (width * height // 2)
    with path.open("wb") as video:
        video.write(b"YUV4MPEG2 W320 H180 F24:1 Ip A1:1 C420jpeg\n")
        for level in (70, 160):
            frame = b"FRAME\n" + bytes([level]) * (width * height) + chroma
            for _ in range(48):
                video.write(frame)


def verify(url, audio_path, video_path, export):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", args=[
            "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
            f"--use-file-for-fake-audio-capture={audio_path}",
            f"--use-file-for-fake-video-capture={video_path}",
        ])
        page = browser.new_page(accept_downloads=True, permissions=["microphone", "camera"])
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.add_init_script("""
const Socket = window.WebSocket;
window.WebSocket = class extends Socket {
  constructor(...args) {
    super(...args);
    window.testSocket = this;
    this.addEventListener("message", event => {
      const data = JSON.parse(event.data);
      if (data.type === "audio") window.testFirstAudio ??= data;
    });
  }
};
""")
        page.goto(url)
        verify_resampling(page)
        expect(page.locator("#mode")).to_have_text("MOCK · Development only")
        page.get_by_role("button", name="Start session").click()
        try:
            expect(page.locator("#connection")).to_have_text("Connected", timeout=8000)
        except AssertionError as error:
            raise AssertionError(page.locator("#notice").inner_text()) from error
        expect(page.locator("#ttfab")).to_have_text(MILLISECONDS, timeout=12000)
        assert page.evaluate("""() => {
          const event = {type: "speech_started", item_id: "stale-test-turn", interrupted_response_id: "older-reply"};
          window.testSocket.dispatchEvent(new MessageEvent("message", {data: JSON.stringify(event)}));
          return document.getElementById("speaking").dataset.state === "active";
        }""")
        expect(page.locator("#local")).to_have_text(MILLISECONDS, timeout=12000)
        expect(page.locator("#upstream")).to_have_text(MILLISECONDS, timeout=12000)
        assert page.evaluate("""() => {
          window.testSocket.dispatchEvent(new MessageEvent("message", {data: JSON.stringify(window.testFirstAudio)}));
          return document.getElementById("speaking").dataset.state === "idle";
        }""")
        expect(page.locator("#speaking")).to_have_attribute("data-state", "active", timeout=12000)
        expect(page.locator("#reduction")).to_have_text(re.compile(r"^\d+(?:\.\d+)?%$"))
        page.get_by_role("button", name="Stop session").click()
        expect(page.locator("#connection")).to_have_text("Offline")
        with page.expect_download() as download:
            page.get_by_role("button", name="Export benchmark JSON").click()
        artifact = download.value.path().read_text(encoding="utf-8")
        result = json.loads(artifact)
        assert result["mode"] == "mock" and result["provider"] == "mock" and result["model"] is None
        assert result["latency"]["ttfab_ms"]["count"] >= 2
        assert result["latency"]["local_stop_ms"]["count"] >= 1
        assert result["latency"]["upstream_ms"]["count"] >= 1
        assert any(row.get("detector") == "local_vad" for row in result["interruptions"].values())
        assert result["modelFrames"] >= 1
        assert result["frames"]["captured"] == result["frames"]["accepted"] + result["frames"]["rejected"]
        assert page.locator("#preview").evaluate("video => video.srcObject === null")
        assert not errors, errors
        if export:
            export.parent.mkdir(parents=True, exist_ok=True)
            export.write_text(artifact, encoding="utf-8")
        browser.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder, socket.socket() as listener, patch.dict(os.environ, {"AI_PROVIDER": "mock"}):
        audio_path = Path(folder) / "microphone.wav"
        video_path = Path(folder) / "camera.y4m"
        microphone_fixture(audio_path)
        camera_fixture(video_path)
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config("app.main:app", log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 8
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.05)
            if not server.started:
                raise RuntimeError("Smoke-test server could not start.")
            verify(f"http://127.0.0.1:{port}", audio_path, video_path, args.export)
        finally:
            server.should_exit = True
            thread.join(timeout=5)
    print("Chrome smoke test passed (mock transport and synthetic media).")


if __name__ == "__main__":
    main()
