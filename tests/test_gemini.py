import asyncio
import os
import math
import unittest
from time import perf_counter
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from google.genai import types

from app.gemini import DEFAULT_MODEL, END_MS, GeminiSession, PCM16, PCM24, live_config, pcm16k
from app.main import app
from app.realtime import PACKET_BYTES, PACKET_MS


class GeminiTests(unittest.IsolatedAsyncioTestCase):
    def test_configuration_and_resampling(self):
        config = live_config(DEFAULT_MODEL)
        self.assertEqual(config.response_modalities, ["AUDIO"])
        self.assertTrue(config.realtime_input_config.automatic_activity_detection.disabled)
        self.assertEqual(config.realtime_input_config.activity_handling, "START_OF_ACTIVITY_INTERRUPTS")
        self.assertIsNotNone(config.input_audio_transcription)
        self.assertEqual(config.input_audio_transcription.language_codes, ["en-US"])
        self.assertIsNotNone(config.output_audio_transcription)
        self.assertEqual(PCM16.unpack(pcm16k((200, 500, 800) * 160))[:4], (300, 700, 300, 700))

    @patch.dict(os.environ, {"AI_PROVIDER": "gemini", "GEMINI_API_KEY": "test-key", "GEMINI_MODEL": DEFAULT_MODEL})
    def test_config_exposes_model_without_key(self):
        with TestClient(app) as client:
            result = client.get("/api/config").json()
        self.assertEqual(result, {"provider": "gemini", "mode": "live", "model": DEFAULT_MODEL, "configured": True})

    async def test_activity_video_and_interrupted_turn(self):
        upstream = AsyncMock()
        session = GeminiSession(AsyncMock(), upstream)
        voice = PCM24.pack(*([1200] * 480))
        silence = bytes(PACKET_BYTES)
        jpeg = b"\xff\xd8fixture"
        session.frames["scene"] = (perf_counter(), "frame1", jpeg)

        async def utterance():
            for _ in range(5):
                await session.ingest(voice)
            for _ in range(math.ceil(END_MS / PACKET_MS)):
                await session.ingest(silence)

        def delta():
            return types.LiveServerMessage(server_content={
                "model_turn": {"parts": [{"inline_data": {"mime_type": "audio/pcm;rate=24000",
                                                         "data": b"\x00\x01" * 240}}]},
            })

        await utterance()
        calls = [call.kwargs for call in upstream.send_realtime_input.await_args_list]
        self.assertIn("activity_start", calls[0])
        self.assertIn("activity_end", calls[-1])
        audio = next(call["audio"] for call in calls if "audio" in call)
        self.assertEqual((audio.mime_type, len(audio.data)), ("audio/pcm;rate=16000", 640))
        self.assertEqual([call["video"].data for call in calls if "video" in call], [jpeg])
        await session.handle_message(delta())
        first = session.active
        for _ in range(4):
            await session.ingest(voice)
        self.assertTrue(first["cut"])
        await session.handle_message(types.LiveServerMessage(server_content={"interrupted": True}))
        await session.handle_message(delta())
        await session.handle_message(types.LiveServerMessage(server_content={"turn_complete": True}))
        for _ in range(math.ceil(END_MS / PACKET_MS)):
            await session.ingest(silence)
        await session.handle_message(delta())
        await session.handle_message(types.LiveServerMessage(server_content={"turn_complete": True}))
        events = []
        session.browser.send_json.side_effect = events.append
        task = asyncio.create_task(session.write_browser())
        try:
            await asyncio.sleep(0)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        cancellation = next(event for event in events if event["type"] == "cancelled")
        self.assertEqual(cancellation["response_id"], first["id"])
        self.assertGreaterEqual(cancellation["upstream_ms"], 0)
        self.assertFalse(any(event["type"] == "audio" and event["response_id"] == first["id"] for event in events))
        self.assertEqual(sum(event["type"] == "audio" for event in events), 1)
        self.assertEqual(sum("video" in call.kwargs for call in upstream.send_realtime_input.await_args_list), 1)

    async def test_40ms_chunks_and_pause_before_actual_endpoint(self):
        upstream = AsyncMock()
        session = GeminiSession(AsyncMock(), upstream, silence_ms=500, chunk_ms=40)
        voice = PCM24.pack(*([1200] * 480))
        silence = bytes(PACKET_BYTES)
        for packet in [*([voice] * 5), *([silence] * 15), voice]:
            await session.ingest(packet)
        self.assertFalse(any("activity_end" in call.kwargs for call in upstream.send_realtime_input.await_args_list))
        for _ in range(25):
            await session.ingest(silence)
        calls = upstream.send_realtime_input.await_args_list
        self.assertIn("activity_end", calls[-1].kwargs)
        self.assertEqual(sum("activity_start" in call.kwargs for call in calls), 1)
        payloads = [call.kwargs["audio"].data for call in calls if "audio" in call.kwargs]
        self.assertTrue(all(len(data) == 1280 for data in payloads[:-1]))
        self.assertEqual(sum(map(len, payloads)), 46 * 640)
        self.assertEqual(session.waiting[0]["turn"]["profile"]["server_vad_audio_ms"], 500)

    async def test_repeated_unanswered_turns_replace_stale_metadata(self):
        session = GeminiSession(AsyncMock(), AsyncMock(), silence_ms=500)
        voice = PCM16.pack(*([1500] * 320))
        silence = bytes(PCM16.size)
        for _ in range(10):
            for packet in [voice] * 5 + [silence] * 25:
                await session.ingest(packet)
        self.assertEqual(len(session.waiting), 1)
        events = list(session.output._queue)
        self.assertEqual(sum(event.get("status") == "superseded" for event in events), 9)
        self.assertEqual(sum(event["type"] == "cancelled" for event in events), 0)

    async def test_shared_playback_gate_rejects_loud_echo_and_allows_barge(self):
        upstream = AsyncMock()
        session = GeminiSession(AsyncMock(), upstream)
        loud = PCM16.pack(*([2000] * 320))
        for _ in range(25):
            await session.ingest(b"" + loud)
        upstream.send_realtime_input.assert_not_awaited()
        for _ in range(3):
            await session.ingest(b"" + loud)
        upstream.send_realtime_input.assert_not_awaited()
        await session.ingest(b"" + loud)
        self.assertIn("activity_start", upstream.send_realtime_input.await_args_list[0].kwargs)

    async def test_terminal_marker_does_not_consume_next_pending_turn(self):
        session = GeminiSession(AsyncMock(), AsyncMock())
        loud = PCM16.pack(*([1200] * 320))
        silence = bytes(PCM16.size)

        async def speech():
            for packet in [loud] * 5 + [silence] * 25:
                await session.ingest(packet)

        await speech()
        first = session.waiting[0]
        await session.handle_message(types.LiveServerMessage(server_content={"generation_complete": True}))
        self.assertIsNone(session.active)
        await speech()
        second = session.waiting[0]
        self.assertIsNot(second, first)
        await session.handle_message(types.LiveServerMessage(server_content={"turn_complete": True}))
        self.assertIs(session.waiting[0], second)
        await session.handle_message(types.LiveServerMessage(server_content={"generation_complete": True}))
        statuses = [event["status"] for event in session.output._queue if event["type"] == "response_done"]
        self.assertEqual(statuses, ["completed", "completed"])

    async def test_pending_turn_watchdog_fails_instead_of_remaining_connected(self):
        session = GeminiSession(AsyncMock(), AsyncMock())
        session.waiting.append({"id": "no-provider-output"})
        session.last_progress = perf_counter() - 21
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(2):
                await session.watch_progress()

    async def test_sixty_seconds_of_ordered_audio_under_pressure(self):
        session = GeminiSession(AsyncMock(), AsyncMock())
        total = 3000  # 60 seconds of 20 ms packets.
        payloads = [index.to_bytes(2, "little") * 320 for index in range(total)]
        consumed = []
        pause = asyncio.Event()

        async def slow_ingest(packet, _arrival):
            if not consumed:
                await pause.wait()
            consumed.append(packet)
            if len(consumed) % 8 == 0:
                await asyncio.sleep(0)

        session.ingest = slow_ingest
        session.browser.send_json = AsyncMock()
        worker = asyncio.create_task(session.write_upstream())
        output = asyncio.create_task(session.write_browser())

        async def produce():
            for index, packet in enumerate(payloads):
                session.store_frame("latest", str(index), "", b"jpeg")
                await session.enqueue_audio(packet)
        producer = asyncio.create_task(produce())
        try:
            async with asyncio.timeout(2):
                while not session.audio.full():
                    await asyncio.sleep(0)
            self.assertFalse(producer.done())
            await session.emit("warning", urgent=True, message="provider delayed")
            await asyncio.sleep(0)
            self.assertEqual(session.browser.send_json.await_args.args[0]["type"], "warning")
            pause.set()
            await asyncio.wait_for(producer, timeout=5)
            while len(consumed) < total:
                await asyncio.sleep(0)
            self.assertEqual(consumed, payloads)
            self.assertEqual(session.frames["latest"][1], str(total - 1))
        finally:
            for task in (worker, output, producer):
                task.cancel()
            await asyncio.gather(worker, output, producer, return_exceptions=True)

    async def test_full_browser_output_yields_to_control(self):
        session = GeminiSession(AsyncMock(), AsyncMock())
        for index in range(session.output.maxsize):
            await session.emit("transcript", text=str(index))
        waiting = asyncio.create_task(session.emit("transcript", text="last"))
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        await session.emit("interrupted", urgent=True, response_id="old")
        sender = asyncio.create_task(session.write_browser())
        try:
            await asyncio.wait_for(waiting, timeout=2)
            async with asyncio.timeout(2):
                while session.browser.send_json.await_count < session.output.maxsize + 2:
                    await asyncio.sleep(0)
            sent = [call.args[0] for call in session.browser.send_json.await_args_list]
            self.assertEqual(sent[0]["type"], "interrupted")
            self.assertEqual([event["text"] for event in sent[1:]],
                             [str(i) for i in range(session.output.maxsize)] + ["last"])
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
