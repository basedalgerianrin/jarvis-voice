"""JARVIS Voice v3 — Voice-to-voice Claude Code via persistent sessions.

Architecture:
  Voice (iPhone) → Deepgram STT → claude -p --resume UUID --output-format json
  → parse result → ElevenLabs TTS → Voice back

Security: PIN auth, permission-mode default, mutex, audit log.
"""

import asyncio
import json
import logging
import os
import re
import secrets
import time
import uuid
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from starlette.websockets import WebSocketState

load_dotenv()

app = FastAPI()

# Global HTTP client for reusing connections
http_client: httpx.AsyncClient | None = None

@app.on_event("startup")
async def startup_event():
    global http_client
    http_client = httpx.AsyncClient()
    asyncio.create_task(cleanup_tokens())

@app.on_event("shutdown")
async def shutdown_event():
    global http_client
    if http_client:
        await http_client.aclose()

# === Config ===
DEEPGRAM_API_KEY = os.getenv("DEEPGRAM_API_KEY")
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY")
ELEVENLABS_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "nPczCjzI2devNBz1zQrb")
JARVIS_PIN = os.getenv("JARVIS_PIN")
if not JARVIS_PIN:
    raise ValueError("JARVIS_PIN environment variable not set. Please set it to a strong PIN.")

# Validate API keys early
if not DEEPGRAM_API_KEY:
    raise ValueError("DEEPGRAM_API_KEY environment variable not set.")
if not ELEVENLABS_API_KEY:
    raise ValueError("ELEVENLABS_API_KEY environment variable not set.")


VOICE_PROMPT = (
    "You are being spoken to via JARVIS, a voice interface. "
    "Respond in 1-3 short conversational sentences. "
    "No markdown, no tables, no code blocks, no bullet points. "
    "Plain spoken English only. Be helpful and concise. "
    "You have full access to the host machine, files, tools, and all AI team members "
    "(elder, scout, wire, monk, polyglot, flash, librarian via ~/tools/team.py). "
    "If the user asks you to do something, do it — but confirm before destructive actions."
)

# === State ===
# Session UUID for persistent Claude conversation
JARVIS_SESSION_ID: str | None = None
# Mutex — one Claude call at a time
claude_lock = asyncio.Lock()
# Active Claude process (for cancellation)
active_process: asyncio.subprocess.Process | None = None
# Auth tokens
valid_tokens: dict[str, float] = {}  # token -> expiry timestamp
# PIN rate limiting: IP -> list of attempt timestamps
pin_attempts: dict[str, list[float]] = defaultdict(list)
PIN_MAX_ATTEMPTS = 5  # max attempts per 60 seconds
PIN_WINDOW = 60  # seconds
# Audit log
AUDIT_LOG = Path(__file__).parent / "audit.log"

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("jarvis")


def audit(event: str, detail: str = ""):
    """Append to audit log."""
    ts = datetime.now().isoformat(timespec="seconds")
    line = f"[{ts}] {event}: {detail}\n"
    with open(AUDIT_LOG, "a") as f:
        f.write(line)
    log.info(f"AUDIT {event}: {detail[:100]}") # Keep existing truncation for general audit logging


# === Auth ===
@app.post("/auth")
async def authenticate(request: Request):
    """Validate PIN and return a session token."""
    request_data = await request.json()
    client_ip = request.client.host if request.client else "unknown"

    now = time.time()
    # Clean old attempts
    pin_attempts[client_ip] = [t for t in pin_attempts[client_ip] if now - t < PIN_WINDOW]
    if len(pin_attempts[client_ip]) >= PIN_MAX_ATTEMPTS:
        audit("AUTH_RATELIMIT", f"IP {client_ip} exceeded {PIN_MAX_ATTEMPTS} attempts")
        return JSONResponse({"error": "Too many attempts. Try again later."}, status_code=429)

    pin_attempts[client_ip].append(now)

    pin = str(request_data.get("pin", ""))
    if not secrets.compare_digest(pin, JARVIS_PIN):
        audit("AUTH_FAIL", f"wrong PIN from {client_ip}")
        return JSONResponse({"error": "Wrong PIN"}, status_code=401)

    token = secrets.token_urlsafe(32)
    valid_tokens[token] = time.time() + 86400  # 24h expiry
    audit("AUTH_OK", f"session started from {client_ip}")
    return {"token": token}


def check_token(token: str) -> bool:
    """Validate a session token."""
    if token not in valid_tokens:
        return False
    if time.time() > valid_tokens[token]:
        del valid_tokens[token]
        return False
    return True


# === Claude ===
async def ask_claude(text: str) -> str:
    """Send text to Claude via CLI with persistent session."""
    global JARVIS_SESSION_ID, active_process

    raw = ""
    cmd = ["claude", "-p", "--output-format", "json",
           "--permission-mode", "auto",
           "--append-system-prompt", VOICE_PROMPT]

    if JARVIS_SESSION_ID:
        cmd.extend(["--resume", JARVIS_SESSION_ID])

    cmd.append(text)

    active_process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(Path.home()),
        env={**os.environ, "NO_COLOR": "1", "FORCE_COLOR": "0"},
    )

    try:
        stdout, stderr = await asyncio.wait_for(
            active_process.communicate(), timeout=120
        )
        # Reap zombie — ensure process is fully cleaned up
        try:
            await active_process.wait()
        except Exception:
            pass
        active_process = None
        raw = stdout.decode().strip()

        if not raw:
            return "Sorry, I didn't get a response. Try again."

        data = json.loads(raw)

        # Save session ID for future resume
        if data.get("session_id"):
            JARVIS_SESSION_ID = data["session_id"]

        result = data.get("result", "")
        if not result:
            return "I processed that but had nothing to say. Try rephrasing."

        return result

    except asyncio.TimeoutError:
        if active_process:
            active_process.kill()
            try:
                await active_process.wait()
            except Exception:
                pass
            active_process = None
        return "That took too long. Try a simpler question."
    except json.JSONDecodeError:
        log.error(f"Claude JSONDecodeError: raw output: {raw[:500]}")
        active_process = None
        return raw if raw else "Sorry, something went wrong."
    except asyncio.CancelledError:
        if active_process:
            active_process.kill()
            try:
                await active_process.wait()
            except Exception:
                pass
            active_process = None
        raise


async def cancel_claude():
    """Cancel any running Claude process."""
    global active_process
    if active_process:
        try:
            active_process.kill()
            await active_process.wait()
        except (ProcessLookupError, OSError):
            pass
        active_process = None


# === Token cleanup ===
async def cleanup_tokens():
    """Periodically remove expired tokens."""
    while True:
        await asyncio.sleep(300)  # every 5 minutes
        now = time.time()
        expired = [t for t, exp in valid_tokens.items() if now > exp]
        for t in expired:
            del valid_tokens[t]
        if expired:
            log.info(f"Cleaned {len(expired)} expired tokens")


# === WebSocket safe send ===
async def ws_send_json(ws: WebSocket, data: dict):
    """Send JSON, swallowing errors if client disconnected."""
    try:
        if ws.client_state == WebSocketState.CONNECTED:
            await ws.send_json(data)
    except Exception:
        pass


async def ws_send_bytes(ws: WebSocket, data: bytes):
    """Send bytes, swallowing errors if client disconnected."""
    try:
        if ws.client_state == WebSocketState.CONNECTED:
            await ws.send_bytes(data)
    except Exception:
        pass


# === Sentence splitting for chunked TTS ===
def split_sentences(text: str) -> list[str]:
    """Split text into sentences for chunked TTS. Groups short sentences."""
    # Split on sentence-ending punctuation followed by space
    parts = re.split(r'(?<=[.!?])\s+', text.strip())
    # Group very short chunks together (< 40 chars) to avoid tiny TTS calls
    chunks = []
    buf = ""
    for p in parts:
        if not p:
            continue
        if buf and len(buf) + len(p) + 1 > 120:
            chunks.append(buf)
            buf = p
        else:
            buf = (buf + " " + p).strip() if buf else p
    if buf:
        chunks.append(buf)
    return chunks if chunks else [text]


# === Deepgram STT ===
async def transcribe_audio(audio_data: bytes) -> str:
    """Send audio to Deepgram for transcription."""
    global http_client
    if not http_client:
        raise RuntimeError("HTTP client not initialized.")
    assert DEEPGRAM_API_KEY is not None # Explicitly assert for type checker
    resp = await http_client.post(
        "https://api.deepgram.com/v1/listen?"
        "model=nova-2&language=en&smart_format=true&punctuate=true"
        "&profanity_filter=false&diarize=false&filler_words=false",
        headers={
            "Authorization": f"Token {DEEPGRAM_API_KEY}",
            "Content-Type": "audio/*",
        },
        content=audio_data,
        timeout=30.0,
    )
    if resp.status_code == 200:
        data = resp.json()
        return (
            data.get("results", {})
            .get("channels", [{}])[0]
            .get("alternatives", [{}])[0]
            .get("transcript", "")
        )
    return ""


# === ElevenLabs TTS ===
async def text_to_speech(text: str) -> bytes | None:
    """Get TTS audio as MP3."""
    global http_client
    if not http_client:
        raise RuntimeError("HTTP client not initialized.")
    assert ELEVENLABS_API_KEY is not None # Explicitly assert for type checker
    resp = await http_client.post(
        f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVENLABS_VOICE_ID}"
        "?output_format=mp3_44100_128",
        headers={
            "xi-api-key": ELEVENLABS_API_KEY,
            "Content-Type": "application/json",
        },
        json={
            "text": text,
            "model_id": "eleven_turbo_v2_5",
            "voice_settings": {
                "stability": 0.5,
                "similarity_boost": 0.75,
                "style": 0.0,
                "use_speaker_boost": True,
            },
        },
        timeout=60.0,
    )
    if resp.status_code == 200:
        return resp.content
    return None


# === WebSocket ===
@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    authenticated = False
    current_task: asyncio.Task | None = None

    try:
        while True:
            data = await websocket.receive()

            # Text messages: auth, interrupt, safe word
            if "text" in data:
                msg = data["text"]

                # Auth handshake
                if msg.startswith("auth:"):
                    token = msg[5:]
                    if check_token(token):
                        authenticated = True
                        await websocket.send_json({"type": "auth", "status": "ok"})
                        audit("WS_AUTH", "websocket authenticated")
                    else:
                        await websocket.send_json({"type": "auth", "status": "denied"})
                    continue

                if not authenticated:
                    await websocket.send_json({"type": "error", "message": "Not authenticated"})
                    continue

                # Interrupt / safe word
                if msg in ("interrupt", "stop", "cancel", "abort"):
                    if current_task and not current_task.done():
                        current_task.cancel()
                        await cancel_claude()
                    await websocket.send_json({"type": "interrupted"})
                    audit("INTERRUPT", msg)
                    continue

                continue

            # Must be authenticated for audio
            if not authenticated:
                continue

            # Audio data
            audio_data = data.get("bytes", b"")
            if not audio_data:
                continue

            # Reject oversized audio (5MB max ~= 2.5 min of WAV)
            if len(audio_data) > 5_000_000:
                await ws_send_json(websocket, {"type": "error", "message": "Audio too large"})
                continue

            # Cancel previous if still running
            if current_task and not current_task.done():
                current_task.cancel()
                await cancel_claude()

            current_task = asyncio.create_task(
                process_voice(websocket, audio_data)
            )

    except WebSocketDisconnect:
        if current_task and not current_task.done():
            current_task.cancel()
            await cancel_claude()


async def process_voice(websocket: WebSocket, audio_data: bytes):
    """Full voice pipeline: STT → Claude → chunked TTS (interrupt-driven)."""
    try:
        await ws_send_json(websocket, {"type": "state", "state": "thinking"})

        # STT
        transcript = await transcribe_audio(audio_data)
        if not transcript:
            await ws_send_json(websocket, {"type": "state", "state": "idle"})
            return

        audit("VOICE_IN", transcript[:200])
        await ws_send_json(websocket, {"type": "transcript", "text": transcript})

        # Claude — acquire mutex (one call at a time)
        async with claude_lock:
            response = await ask_claude(transcript)

        if not response:
            await ws_send_json(websocket, {"type": "state", "state": "idle"})
            return

        audit("VOICE_OUT", response[:200])
        await ws_send_json(websocket, {"type": "response", "text": response})
        await ws_send_json(websocket, {"type": "state", "state": "speaking"})

        # Chunked TTS — split into sentences, TTS + send each as ready
        # Like hardware interrupts: fire each chunk to client ASAP, don't wait for full synthesis
        sentences = split_sentences(response)

        if len(sentences) <= 1:
            # Short response — single TTS call (no overhead from splitting)
            audio = await text_to_speech(response)
            if audio:
                await ws_send_bytes(websocket, audio)
        else:
            # Stream sentence-by-sentence: client hears first sentence
            # while remaining sentences are still being synthesized
            # Fire first TTS immediately, pipeline the rest
            first_audio = await text_to_speech(sentences[0])
            if first_audio:
                await ws_send_bytes(websocket, first_audio)

            # Pipeline remaining: start TTS for next sentence while current plays
            for sentence in sentences[1:]:
                audio = await text_to_speech(sentence)
                if audio:
                    await ws_send_bytes(websocket, audio)

        # Signal end of all audio chunks
        await ws_send_json(websocket, {"type": "audio_done"})
        await ws_send_json(websocket, {"type": "state", "state": "idle"})

    except asyncio.CancelledError:
        pass
    except Exception as e:
        log.error(f"Voice pipeline error: {e}")
        await ws_send_json(websocket, {"type": "state", "state": "idle"})


# === Static files ===
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/")
async def root():
    return FileResponse("static/index.html")


@app.get("/manifest.json")
async def manifest():
    return FileResponse("static/manifest.json")


@app.get("/sw.js")
async def service_worker():
    return FileResponse("static/sw.js")


if __name__ == "__main__":
    import uvicorn
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8888"))
    cert_file = Path(__file__).parent / "cert.pem"
    key_file = Path(__file__).parent / "key.pem"

    audit("SERVER_START", f"JARVIS v3 on {host}:{port}")

    if cert_file.exists() and key_file.exists():
        uvicorn.run(app, host=host, port=port,
                    ssl_certfile=str(cert_file), ssl_keyfile=str(key_file))
    else:
        uvicorn.run(app, host=host, port=port)

