"""Opt-in controlled Gemini Live VAD and audio packet comparison."""
import argparse
import asyncio
import json
import logging
import math
import statistics
import tempfile
import wave
from pathlib import Path
from time import perf_counter

from google.genai import types

from app.gemini import DEFAULT_MODEL, PCM24, gemini_client, live_config, pcm16k
from app.main import settings
from tests.gemini_live import make_speech


def packets(path):
    with wave.open(str(path), "rb") as wav:
        pcm = wav.readframes(wav.getnframes())
    pcm += bytes(-len(pcm) % PCM24.size)
    source = [PCM24.unpack_from(pcm, offset) for offset in range(0, len(pcm), PCM24.size)]
    voiced = [index for index, data in enumerate(source)
              if sum(sample * sample for sample in data) / len(data) > 290 ** 2]
    return [pcm16k(data) for data in source[voiced[0]:voiced[-1] + 1]]


async def read_turn(session, timing):
    first = None
    async with asyncio.timeout(15):
        async for message in session.receive():
            content = message.server_content
            if not content:
                continue
            if first is None and content.model_turn and any(
                part.inline_data and (part.inline_data.mime_type or "").startswith("audio/pcm")
                for part in content.model_turn.parts or []
            ):
                first = perf_counter()
                timing["first_seen"] = first
            if content.turn_complete:
                break
    return first


async def measure(session, fixture, mode, silence_ms, chunk_ms):
    buffer = bytearray()
    # This known fixture end remains fixed across all VAD configurations.
    start = perf_counter()
    speech_end = start + (len(fixture) + 8) * 0.020
    timing = {}
    read = asyncio.create_task(read_turn(session, timing))
    if mode == "manual":
        await session.send_realtime_input(activity_start=types.ActivityStart())
    send_at = None
    tail = math.ceil(silence_ms / 20) if mode == "manual" else 24
    stream = [bytes(640)] * 8 + fixture + [bytes(640)] * tail
    try:
        for index, packet in enumerate(stream, 1):
            await asyncio.sleep(max(0, start + index * 0.020 - perf_counter()))
            buffer.extend(packet)
            if len(buffer) >= chunk_ms * 32 or index == len(stream):
                await session.send_realtime_input(
                    audio=types.Blob(data=bytes(buffer), mime_type="audio/pcm;rate=16000")
                )
                buffer.clear()
            if timing.get("first_seen", math.inf) < speech_end:
                break
        if mode == "manual":
            send_at = perf_counter()
            await session.send_realtime_input(activity_end=types.ActivityEnd())
        first = await read
        return {
            "ttfab_ms": (first - speech_end) * 1000 if first else None,
            "provider_ms": (first - send_at) * 1000 if first and send_at else None,
            "premature": first is not None and first < speech_end,
        }
    finally:
        read.cancel()
        await asyncio.gather(read, return_exceptions=True)


def describe(samples):
    values = sorted(row["ttfab_ms"] for row in samples if row["ttfab_ms"] is not None and not row["premature"])
    if not values:
        return {"count": 0}
    return {"count": len(values), "min": values[0], "max": values[-1], "mean": statistics.mean(values),
            "median": statistics.median(values), "p95": values[math.ceil(len(values) * .95) - 1],
            "below_500_pct": 100 * sum(value < 500 for value in values) / len(values)}


async def run(folder, output):
    provider, model, key = settings()
    if provider != "gemini" or model != DEFAULT_MODEL or not key:
        raise ValueError("This matrix requires the configured 3.8 free-tier project.")
    fixtures = [packets(Path(folder) / f"{i}.wav") for i in (1, 2)]
    cases = [(model, "manual", duration, 20, 160, "local") for duration in (180, 100, 150, 200, 300)]
    cases += [(model, "manual", 180, 40, 160, "local"),
              ("gemini-4-live", "manual", 180, 20, 160, "local")]
    cases += [(model, "automatic", duration, 20, 20, "LOW") for duration in (100, 150, 200, 300)]
    cases += [(model, "automatic", 150, 40, 100, "HIGH")]
    result = {"provider": "gemini", "mode": "live", "source": "paced Windows speech PCM, direct SDK",
              "cases": []}
    output.parent.mkdir(parents=True, exist_ok=True)
    async with gemini_client(key) as client:
        for candidate, mode, silence, chunk, prefix, sensitivity in cases:
            config = live_config(candidate)
            if mode == "automatic":
                config.realtime_input_config.automatic_activity_detection = types.AutomaticActivityDetection(
                    disabled=False, prefix_padding_ms=prefix, silence_duration_ms=silence,
                    end_of_speech_sensitivity=f"END_SENSITIVITY_{sensitivity}",
                )
            case = {"model": candidate, "vad": mode, "silence_ms": silence, "chunk_ms": chunk,
                    "prefix_ms": prefix, "end_sensitivity": sensitivity, "samples": []}
            try:
                async with asyncio.timeout(45):
                    async with client.live.connect(model=candidate, config=config) as session:
                        for fixture in fixtures:
                            case["samples"].append(await measure(session, fixture, mode, silence, chunk))
            except Exception as exc:
                case["error"] = type(exc).__name__
            case["ttfab_ms"] = describe(case["samples"])
            result["cases"].append(case)
            output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
            print(candidate, mode, silence, chunk, case["ttfab_ms"], case.get("error", ""), flush=True)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", type=Path, required=True)
    arguments = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        try:
            make_speech(directory)
            asyncio.run(run(directory, arguments.export))
        except Exception as exc:
            print("Latency sweep failed:", type(exc).__name__)
            raise SystemExit(1)
