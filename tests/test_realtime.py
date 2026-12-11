import base64
import os
import struct
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import app
from app.realtime import PACKET_BYTES, Mock, configuration


class RecordingMock(Mock):
    def __init__(self, recorded):
        super().__init__()
        self.recorded = recorded

    async def send(self, event):
        self.recorded.append(event)
        await super().send(event)


class RealtimeTests(unittest.TestCase):
    @staticmethod
    def receive_until(socket, kind):
        for _ in range(100):
            event = socket.receive_json()
            if event["type"] == kind:
                return event
        raise AssertionError(f"No {kind} event within 100 messages")

    @staticmethod
    def utterance(socket):
        for _ in range(6):
            socket.send_bytes(struct.pack("<480h", *([1800] * 480)))
        for _ in range(13):
            socket.send_bytes(bytes(PACKET_BYTES))

    def test_ga_audio_configuration(self):
        session = configuration("gpt-realtime", "marin")["session"]
        self.assertEqual(session["type"], "realtime")
        self.assertEqual(session["output_modalities"], ["audio"])
        self.assertEqual(session["audio"]["input"]["format"], {"type": "audio/pcm", "rate": 24000})
        vad = session["audio"]["input"]["turn_detection"]
        self.assertFalse(vad["create_response"])
        self.assertFalse(vad["interrupt_response"])

    def test_static_assets_and_config_hide_credentials(self):
        with patch.dict(os.environ, {"AI_PROVIDER": "openai", "OPENAI_API_KEY": "unit-test-key"}):
            with TestClient(app) as client:
                for path in ("/", "/dashboard.js", "/vision.js", "/capture.js", "/style.css", "/api/config"):
                    with self.subTest(path=path):
                        response = client.get(path)
                        self.assertEqual(response.status_code, 200)
                        self.assertNotIn("unit-test-key", response.text)
                self.assertTrue(client.get("/api/config").json()["configured"])

    def test_live_requires_key_without_falling_back_to_mock(self):
        with patch.dict(os.environ, {"AI_PROVIDER": "openai", "OPENAI_API_KEY": ""}):
            with TestClient(app) as client, client.websocket_connect("/ws") as socket:
                self.assertFalse(client.get("/api/config").json()["configured"])
                self.assertIn("OPENAI_API_KEY", self.receive_until(socket, "fatal")["message"])

    def test_foreign_browser_origin_is_rejected(self):
        with TestClient(app) as client:
            with self.assertRaises(WebSocketDisconnect) as error:
                with client.websocket_connect("/ws", headers={"origin": "https://foreign.invalid"}):
                    pass
            self.assertEqual(error.exception.code, 1008)

    @patch.dict(os.environ, {"AI_PROVIDER": "mock"})
    def test_stream_image_context_barge_and_next_turn(self):
        recorded = []
        with patch("app.main.Mock", side_effect=lambda: RecordingMock(recorded)):
            with TestClient(app) as client, client.websocket_connect("/ws") as socket:
                self.assertEqual(socket.receive_json()["mode"], "mock")
                image = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8fixture").decode()
                for slot in ("latest", "scene"):
                    socket.send_json({"type": "frame", "slot": slot, "id": slot, "image": image})
                self.utterance(socket)
                delta = self.receive_until(socket, "audio")
                self.assertEqual(len(base64.b64decode(delta["delta"])), 1920)
                self.assertGreaterEqual(delta["inference_ms"], 0)
                socket.send_json({"type": "barge", "response_id": delta["response_id"],
                                  "item_id": delta["item_id"], "played_ms": 12})
                cancelled = self.receive_until(socket, "cancelled")
                self.assertEqual(cancelled["response_id"], delta["response_id"])
                self.assertGreaterEqual(cancelled["upstream_ms"], 0)
                done = socket.receive_json()
                self.assertEqual((done["type"], done["status"]), ("response_done", "cancelled"))
                self.utterance(socket)
                next_delta = self.receive_until(socket, "audio")
                self.assertNotEqual(next_delta["response_id"], delta["response_id"])
                # Wait for the ASGI endpoint to finish cleaning up the active
                # mock stream before TestClient cancels its portal task.
                socket.send_bytes(b"end-test")
                self.receive_until(socket, "fatal")
                self.assertEqual(socket.receive()["type"], "websocket.close")
        controls = [event for event in recorded if event["type"] != "input_audio_buffer.append"]
        self.assertEqual([event["type"] for event in controls], [
            "session.update", "conversation.item.create", "response.create", "response.cancel",
            "conversation.item.truncate", "conversation.item.delete", "conversation.item.create",
            "response.create",
        ])
        self.assertEqual(len(controls[1]["item"]["content"]), 2)
        self.assertEqual(controls[4]["audio_end_ms"], 12)
        self.assertEqual(controls[5]["item_id"], controls[1]["item"]["id"])

    @patch.dict(os.environ, {"AI_PROVIDER": "mock"})
    def test_socket_rejects_malformed_pcm(self):
        with TestClient(app) as client, client.websocket_connect("/ws") as socket:
            self.assertEqual(socket.receive_json()["type"], "ready")
            socket.send_bytes(b"short")
            self.assertEqual(socket.receive_json()["type"], "fatal")


if __name__ == "__main__":
    unittest.main()
