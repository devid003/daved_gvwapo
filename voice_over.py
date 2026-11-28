"""Free keyless Edge TTS integration. Provider availability and limits are outside this app's control."""
import datetime as dt
import logging
import os
import tempfile
import time
from collections import deque
import edge_tts
from starlette.background import BackgroundTask
from starlette.responses import FileResponse, JSONResponse

log = logging.getLogger("voiceover")
_RECENT = deque(maxlen=120)
_LAST = {}
VOICES = {
    "fil-PH-BlessicaNeural": "Filipino · Blessica (Female)",
    "fil-PH-AngeloNeural": "Filipino · Angelo (Male)",
    "en-US-AriaNeural": "English · Aria (Female)",
    "en-US-GuyNeural": "English · Guy (Male)",
    "en-GB-SoniaNeural": "English UK · Sonia (Female)",
    "en-GB-RyanNeural": "English UK · Ryan (Male)",
}
def _log(user, status, message, elapsed=None):
    _RECENT.appendleft({"time": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "user": str(user)[:40], "status": status, "message": str(message)[:220], "elapsed_ms": elapsed})
async def generate(request):
    user = request.session.get("member", "member")
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "message": "Invalid request body."}, status_code=400)
    text = str(data.get("text", "")).strip()
    voice = str(data.get("voice", "fil-PH-BlessicaNeural"))
    rate = str(data.get("rate", "0%"))
    if not text:
        return JSONResponse({"ok": False, "message": "Enter text to generate."}, status_code=400)
    if len(text) > 5000:
        return JSONResponse({"ok": False, "message": "Maximum 5,000 characters per generation."}, status_code=400)
    if voice not in VOICES:
        return JSONResponse({"ok": False, "message": "Choose a supported voice."}, status_code=400)
    if rate not in {"-20%", "-10%", "0%", "+10%", "+20%"}:
        rate = "0%"
    now = time.monotonic()
    if now - _LAST.get(str(user), 0) < 3:
        return JSONResponse({"ok": False, "message": "Please wait a moment before generating again."}, status_code=429)
    _LAST[str(user)] = now
    started, tmp = time.monotonic(), None
    _log(user, "RUNNING", f"Generating {len(text)} characters · {VOICES[voice]}")
    try:
        fd, tmp = tempfile.mkstemp(prefix="voiceover_", suffix=".mp3")
        os.close(fd)
        await edge_tts.Communicate(text, voice, rate=rate).save(tmp)
        elapsed, size = round((time.monotonic() - started) * 1000), os.path.getsize(tmp)
        if not size:
            raise RuntimeError("TTS service returned an empty audio file.")
        _log(user, "SUCCESS", f"Audio generated · {size:,} bytes", elapsed)
        return FileResponse(tmp, media_type="audio/mpeg", filename="syndicate-voiceover.mp3", background=BackgroundTask(lambda: os.path.exists(tmp) and os.unlink(tmp)))
    except Exception as exc:
        elapsed = round((time.monotonic() - started) * 1000)
        log.exception("Voice-over generation failed")
        _log(user, "ERROR", f"{type(exc).__name__}: {exc}", elapsed)
        if tmp:
            try: os.unlink(tmp)
            except OSError: pass
        return JSONResponse({"ok": False, "message": "Free TTS service is unavailable right now. Try again shortly."}, status_code=502)
async def logs(request):
    return JSONResponse({"ok": True, "logs": list(_RECENT)[:60]})
