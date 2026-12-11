import asyncio
import base64
import logging
import math
import os
import struct
from collections import deque
from time import perf_counter
from uuid import uuid4

from google import genai
from google.genai import types

from app.realtime import PACKET_MS, Session

DEFAULT_MODEL = "gemini-3.8-live"
FREE_MODELS = (DEFAULT_MODEL, "gemini-4-live", "gemini-3.1-flash-live-preview",
               "gemini-2.5-flash-native-audio-preview-12-2025")
END_MS = 500
PCM24 = struct.Struct("<480h")
PCM16 = struct.Struct("<320h")
logger = logging.getLogger("uvicorn.error").getChild("gemini")

# SDK diagnostics can include upstream material or request details.
logging.getLogger("google.genai").setLevel(logging.CRITICAL + 1)


def live_config(model):
    return types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=(
            "The user is speaking English. Respond in English, including to brief greetings. "
            "Respond only to deliberate user speech. Stay silent for noise, echo, silence or camera changes alone. "
            "Answer in one concise spoken sentence unless asked for detail. "
            "For objects, inspect the newest frame and describe distinguishing features. "
            "Ask for a closer view when uncertain rather than guessing."
        ),
        media_resolution="MEDIA_RESOLUTION_MEDIUM",
        input_audio_transcription={"language_codes": ["en-US"]} if model in (DEFAULT_MODEL, "gemini-4-live") else {},
        output_audio_transcription={},
        speech_config={"language_code": "en-US"} if model in (DEFAULT_MODEL, "gemini-4-live") else None,
        context_window_compression={"sliding_window": {}},
        realtime_input_config={
            "automatic_activity_detection": {"disabled": True},
            "activity_handling": "START_OF_ACTIVITY_INTERRUPTS",
            "turn_coverage": "TURN_INCLUDES_ONLY_ACTIVITY",
        },
        thinking_config={"thinking_level": "MINIMAL"} if model in ("gemini-4-live", "gemini-3.1-flash-live-preview")
        else {"thinking_budget": 0} if model.startswith("gemini-2.5-") else None,
    )


def gemini_client(key):
    return genai.Client(api_key=key, vertexai=False, http_options={"api_version": "v1beta"}).aio


def pcm16k(samples):
    # Two output samples per three input samples. Each 20 ms packet aligns
    # exactly with both rates, so there is no fractional state between packets.
    converted = []
    for a, b, c in zip(samples[::3], samples[1::3], samples[2::3]):
        converted.extend(((2 * a + b) // 3, (b + 2 * c) // 3))
    return PCM16.pack(*converted)


class GeminiSession(Session):
    packet_sizes = (PCM16.size, PCM16.size + 1, PCM24.size)

    def __init__(self, browser, upstream, silence_ms=None, chunk_ms=None):
        super().__init__(browser, upstream)
        self.silence_ms = silence_ms if silence_ms is not None else max(400, int(os.getenv("GEMINI_SILENCE_MS", END_MS)))
        self.chunk_ms = chunk_ms if chunk_ms is not None else int(os.getenv("GEMINI_CHUNK_MS", PACKET_MS))
        if not 100 <= self.silence_ms <= 2000 or self.chunk_ms not in (20, 40):
            raise ValueError("Invalid Gemini VAD or upstream chunk configuration.")
        self.preroll = deque(maxlen=15)
        self.chunk = bytearray()
        self.audio_ms = 0
        self.noise = 130.0
        self.voiced_run = 0
        self.last_voice_ms = 0
        self.last_frame_time = -math.inf
        self.last_frame_id = None
        self.last_jpeg = None
        self.last_turn_frame = None
        self.waiting = deque(maxlen=1)
        self.vad_turn = None
        self.last_progress = perf_counter()
        self.marker_pending = False
        self.recent_response = None
        self.session_id = uuid4().hex[:8]
        self.extra_workers = (self.watch_progress,)

    async def watch_progress(self):
        while True:
            await asyncio.sleep(1)
            if (self.active or self.waiting) and perf_counter() - self.last_progress > 20:
                logger.warning("Gemini %s stalled (active=%s pending=%s processed=%s)",
                               self.session_id, bool(self.active), len(self.waiting), self.audio_processed)
                raise TimeoutError("Gemini turn made no progress.")

    async def interrupt(self, event):
        matched = bool(self.active and self.active["id"] == event.get("response_id"))
        logger.info("Gemini %s browser stopped playback (%s, generating=%s)", self.session_id,
                    event.get("reason") if event.get("reason") in {
                        "local_vad", "server_vad_notification", "upstream_notification", "playback_overflow",
                    } else "unspecified", matched)
        if matched:
            self.active["cut"] = True

    async def write_upstream(self):
        while True:
            packet, arrived = await self.audio.get()
            async with asyncio.timeout(12):
                await self.ingest(packet, arrived)
            await self.audio_consumed()

    async def enqueue_audio(self, packet):
        await self.put(self.audio, (packet, perf_counter()), "microphone ingress")

    def store_frame(self, slot, identity, image, jpeg):
        self.frames[slot] = (perf_counter(), identity, jpeg)

    async def ingest(self, packet, arrived=None):
        entered = perf_counter()
        arrived = entered if arrived is None else arrived
        flags = packet[0] if len(packet) == PCM16.size + 1 else None
        if flags is not None:
            packet = packet[1:]
            if flags & 4:
                # Keep packet timing while keeping correlated speaker leakage
                # out of the provider's speech pre-roll.
                packet = bytes(PCM16.size)
        samples = PCM16.unpack(packet) if len(packet) == PCM16.size else PCM24.unpack(packet)
        self.audio_ms += PACKET_MS
        energy = math.sqrt(sum(sample * sample for sample in samples) / len(samples))
        browser_playback = flags is not None and bool(flags & 1)
        playing = browser_playback or bool(self.active and self.active["bytes"])
        threshold = max(450, self.noise * 4) if playing and not self.vad_turn else max(260, self.noise * 2.7)
        voiced = energy > threshold
        if flags is not None and not self.vad_turn:
            voiced = voiced and bool(flags & 2)
        if voiced:
            self.voiced_run += 1
            self.last_voice_ms = self.audio_ms
            self.last_voice_arrived = arrived
        else:
            self.voiced_run = 0
            if not playing:
                self.noise = self.noise * 0.98 + energy * 0.02
        if not self.vad_turn:
            self.preroll.append(packet)
            if self.voiced_run < (4 if playing else 5):
                return
            self.vad_turn = {
                "id": "gem_response_" + uuid4().hex, "cut": False, "bytes": 0,
                "turn": {"id": "gem_user_" + uuid4().hex},
                "input_text": "", "output_text": "",
            }
            response = self.active or (self.waiting[0] if self.waiting else None)
            await self.emit("speech_started", urgent=True, item_id=self.vad_turn["turn"]["id"],
                            interrupted_response_id=response["id"] if response else None)
            logger.info("Gemini %s activity started (%s)", self.session_id,
                        "credible playback-time speech" if playing else "sustained speech")
            if response:
                response["cut"] = True
                if response["bytes"] and not response.get("cancel_at"):
                    response["cancel_at"] = perf_counter()
            await self.upstream.send_realtime_input(activity_start=types.ActivityStart())
            for previous in self.preroll:
                await self.send_audio(previous)
            self.preroll.clear()
        else:
            await self.send_audio(packet)
        if self.audio_ms - self.last_voice_ms >= self.silence_ms:
            turn, self.vad_turn = self.vad_turn, None
            stopped = perf_counter()
            await self.emit("speech_stopped", urgent=True, item_id=turn["turn"]["id"], audio_end_ms=self.audio_ms,
                      silence_ms=self.audio_ms - self.last_voice_ms)
            if self.waiting:
                previous = self.waiting.popleft()
                await self.emit("response_done", response_id=previous["id"], status="superseded")
            await self.flush_audio()
            turn["turn"].update(stopped=stopped, requested=perf_counter(), profile={
                "server_vad_audio_ms": self.audio_ms - self.last_voice_ms,
                "endpoint_audio_queue_ms": (entered - arrived) * 1000,
                "endpoint_audio_processing_ms": (stopped - entered) * 1000,
                "speech_end_ingress_ms": self.last_voice_arrived * 1000,
                "speech_end_audio_offset_ms": self.last_voice_ms,
            })
            self.waiting.append(turn)
            self.last_progress = perf_counter()
            await self.upstream.send_realtime_input(activity_end=types.ActivityEnd())
            turn["turn"]["signal_done"] = perf_counter()
            logger.info("Gemini %s activity ended; awaiting response", self.session_id)
        elif voiced and self.audio.empty():
            await self.send_frame()

    async def send_audio(self, packet):
        self.chunk.extend(packet if len(packet) == PCM16.size else pcm16k(PCM24.unpack(packet)))
        if len(self.chunk) >= PCM16.size * (self.chunk_ms // PACKET_MS):
            await self.flush_audio()

    async def flush_audio(self):
        if not self.chunk:
            return
        await self.upstream.send_realtime_input(
            audio=types.Blob(data=bytes(self.chunk), mime_type="audio/pcm;rate=16000")
        )
        self.chunk.clear()

    async def send_frame(self):
        now = perf_counter()
        if not self.frames or now - self.last_frame_time < 1:
            return
        stamp, identity, jpeg = max(self.frames.values())
        turn_id = self.vad_turn["id"] if self.vad_turn else None
        if now - stamp >= 4 or (turn_id == self.last_turn_frame and
                              (identity == self.last_frame_id or jpeg == self.last_jpeg)):
            return
        await self.upstream.send_realtime_input(
            video=types.Blob(data=jpeg, mime_type="image/jpeg")
        )
        self.last_frame_time = perf_counter()
        self.last_frame_id = identity
        self.last_jpeg = jpeg
        self.last_turn_frame = turn_id
        await self.emit("visual_context", frames=1)

    async def read_upstream(self):
        while True:
            received = False
            async for message in self.upstream.receive():
                received = True
                await self.handle_message(message)
            if not received:
                raise ConnectionError("Gemini closed the receive stream.")

    async def handle_message(self, message):
        if message.go_away:
            await self.emit("warning", urgent=True,
                      message="Gemini will close this connection soon. Start a new session to reconnect.")
        content = message.server_content
        if not content:
            return
        if content.input_transcription and content.input_transcription.text:
            target = self.active or (self.waiting[0] if self.waiting else self.recent_response)
            if self.vad_turn and (not target or target["cut"] or target is self.recent_response):
                target = self.vad_turn
            if target:
                target["input_text"] = (target["input_text"] + content.input_transcription.text)[:10000]
                if target is self.recent_response:
                    await self.emit("transcript", role="user", text=target["input_text"], response_id=target["id"])
        if content.turn_complete and self.marker_pending and not (
                content.model_turn or content.output_transcription or content.interrupted or content.generation_complete):
            self.marker_pending = False
            return
        if not self.active and not self.waiting:
            return
        if not self.active:
            if not (content.model_turn or content.output_transcription or content.interrupted
                    or content.generation_complete or content.turn_complete):
                return
            self.active = self.waiting.popleft()
            logger.info("Gemini %s response started", self.session_id)
        response = self.active
        response_id = response["id"]
        if content.interrupted and not response.get("interrupted"):
            response["cut"] = True
            response["interrupted"] = True
            now = perf_counter()
            await self.emit("interrupted", urgent=True, response_id=response_id,
                            reason="provider_interrupted")
            if "cancel_at" in response and response["bytes"]:
                elapsed = (now - response["cancel_at"]) * 1000
                await self.emit("cancelled", urgent=True, response_id=response_id,
                          upstream_ms=elapsed, upstream_ack_ms=elapsed)
        if content.model_turn or content.output_transcription or content.generation_complete or content.interrupted:
            self.last_progress = perf_counter()
        if content.output_transcription and content.output_transcription.text:
            response["output_text"] = (response["output_text"] + content.output_transcription.text)[:10000]
        if content.model_turn and not response["cut"]:
            for part in content.model_turn.parts or []:
                blob = part.inline_data
                if not part.thought and blob and blob.data and (blob.mime_type or "").startswith("audio/pcm"):
                    await self.forward_audio({
                        "response_id": response_id, "item_id": response_id,
                        "delta": base64.b64encode(blob.data).decode(),
                        "pcm_bytes": len(blob.data),
                    })
        if content.turn_complete or content.generation_complete or content.interrupted:
            for role, field in (("user", "input_text"), ("assistant", "output_text")):
                if response[field] and (role == "user" or not response["cut"]):
                    await self.emit("transcript", role=role, text=response[field], response_id=response_id)
            self.active = None
            self.recent_response = response
            self.marker_pending = not content.turn_complete
            status = "cancelled" if response["cut"] else "completed"
            logger.info("Gemini %s response %s (audio bytes=%s)", self.session_id, status, response["bytes"])
            await self.emit("response_done", response_id=response_id, status=status)
