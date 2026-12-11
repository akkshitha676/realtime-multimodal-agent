import asyncio
import logging
import os
import traceback
from contextlib import AsyncExitStack
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from websockets.exceptions import ConnectionClosed, InvalidStatus

from app.gemini import DEFAULT_MODEL, FREE_MODELS, GeminiSession, gemini_client, live_config
from app.realtime import AUDIO_WINDOW, Mock, OpenAI, Session, configuration

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
app = FastAPI(title="Real-Time Multimodal Voice Agent")
logger = logging.getLogger(__name__)


def settings():
    provider = os.getenv("AI_PROVIDER", "").strip().lower()
    if not provider:
        provider = {"mock": "mock", "live": "openai"}.get(os.getenv("REALTIME_MODE"), "gemini")
    if provider == "gemini":
        return provider, os.getenv("GEMINI_MODEL", "").strip() or DEFAULT_MODEL, os.getenv("GEMINI_API_KEY", "").strip()
    if provider == "openai":
        return provider, os.getenv("OPENAI_REALTIME_MODEL", "gpt-realtime"), os.getenv("OPENAI_API_KEY", "").strip()
    return provider, None, ""


class SetupError(RuntimeError):
    pass


def gemini_unavailable(exc):
    if isinstance(exc, InvalidStatus):
        return exc.response.status_code == 404
    if isinstance(exc, ConnectionClosed) and exc.rcvd and exc.rcvd.code == 1008:
        reason = exc.rcvd.reason.lower()
        return "model" in reason and ("not found" in reason or "not supported" in reason)
    return False


async def connect_gemini(stack, model, key):
    client = await stack.enter_async_context(gemini_client(key))
    candidates = (model, *(candidate for candidate in FREE_MODELS if candidate != model))
    for candidate in candidates:
        try:
            async with asyncio.timeout(12):
                session = await stack.enter_async_context(
                    client.live.connect(model=candidate, config=live_config(candidate))
                )
            return candidate, session
        except (ConnectionClosed, InvalidStatus) as exc:
            if not gemini_unavailable(exc):
                raise
    raise SetupError("No supported free-tier Gemini Live model was available for this key.")


def failure_message(exc, provider):
    if isinstance(exc, SetupError):
        return str(exc)
    if isinstance(exc, asyncio.QueueFull):
        return "An unexpected media buffer error occurred. Start a new session to retry."
    if isinstance(exc, TimeoutError):
        return "The realtime provider stopped making progress. Retry the session."
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return "An invalid media or control message ended the session."
    if provider == "gemini":
        reason = exc.rcvd.reason.lower() if isinstance(exc, ConnectionClosed) and exc.rcvd else ""
        code = exc.response.status_code if isinstance(exc, InvalidStatus) else getattr(exc, "code", None)
        if code == 429 or any(word in reason for word in ("quota", "resource_exhausted", "rate limit")):
            return "Gemini free-tier quota or rate limit reached. Retry when your quota is available."
        if code in (401, 403) or "api key" in reason or "permission" in reason:
            return "Gemini denied access. Check your AI Studio key, project and regional access."
        if "session" in reason and any(word in reason for word in ("expire", "duration", "limit")):
            return "The Gemini session reached its time limit. Start a new session to continue."
        return "Gemini Live disconnected or could not connect. Check your network and start a new session."
    return "The Realtime connection ended. Check credentials, model access and network connectivity."


@app.get("/api/config")
async def config():
    provider, model, key = settings()
    return {"provider": provider, "mode": "mock" if provider == "mock" else "live", "model": model,
            "configured": provider == "mock" or
            (provider == "openai" and bool(key)) or
            (provider == "gemini" and bool(key) and model in FREE_MODELS)}


@app.websocket("/ws")
async def stream(browser: WebSocket):
    origin = browser.headers.get("origin")
    if origin and urlsplit(origin).netloc.lower() != browser.headers.get("host", "").lower():
        await browser.close(code=1008)
        return
    await browser.accept()
    provider, model, key = settings()
    try:
        if provider not in {"gemini", "openai", "mock"}:
            raise SetupError("Set AI_PROVIDER to gemini, openai or mock.")
        if provider != "mock" and not key:
            name = "GEMINI_API_KEY" if provider == "gemini" else "OPENAI_API_KEY"
            raise SetupError(f"Set {name} in .env and restart the server.")
        if provider == "gemini":
            if model not in FREE_MODELS:
                raise SetupError("Set GEMINI_MODEL to a documented free-tier Live model listed in the README.")
            async with AsyncExitStack() as stack:
                connected_model, upstream = await connect_gemini(stack, model, key)
                relay = GeminiSession(browser, upstream)
                await browser.send_json({"type": "ready", "mode": "live", "provider": provider,
                                         "model": connected_model, "vad_mode": "manual",
                                         "silence_ms": relay.silence_ms, "chunk_ms": relay.chunk_ms,
                                         "audio_window": AUDIO_WINDOW, "speech_gate": True})
                await relay.run()
            return
        voice = os.getenv("OPENAI_REALTIME_VOICE", "marin")
        async with Mock() if provider == "mock" else OpenAI(model, key) as upstream:
            await upstream.send(configuration(model, voice))
            async with asyncio.timeout(12):
                while True:
                    event = await upstream.receive()
                    if event["type"] == "session.updated":
                        break
                    if event["type"] == "error":
                        logger.warning("Realtime setup rejected (%s)", event["error"].get("code"))
                        raise SetupError("OpenAI rejected the Realtime session configuration.")
            await browser.send_json({"type": "ready", "mode": "mock" if provider == "mock" else "live",
                                     "provider": provider, "model": model, "audio_window": AUDIO_WINDOW})
            await Session(browser, upstream).run()
    except WebSocketDisconnect:
        return
    except Exception as exc:
        # Provider exception messages may contain request details.
        logger.error("Session failed (%s, %s)\n%s", provider, type(exc).__name__,
                     "".join(traceback.format_tb(exc.__traceback__)))
        message = failure_message(exc, provider)
        try:
            await browser.send_json({"type": "fatal", "message": message})
            await browser.close(code=1011)
        except (RuntimeError, WebSocketDisconnect, OSError):
            pass


app.mount("/", StaticFiles(directory=ROOT / "static", html=True), name="dashboard")
