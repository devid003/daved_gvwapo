"""Free keyless Edge TTS integration. Provider availability and limits are outside this app's control."""
import datetime as dt
import logging
import os
import tempfile
import time
import json
import urllib.request
import urllib.error
import asyncio
from collections import deque
import edge_tts
import db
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
FISH_API = "https://api.fish.audio"

def _fish_key():
    return os.getenv("FISH_API_KEY", "").strip()

def _fish_request(url, method="GET", payload=None, timeout=45):
    headers = {"Authorization": "Bearer " + _fish_key(), "model": "s2.1-pro-free"}
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read(), response.headers.get("Content-Type", "")

async def _edge_voice_library():
    """Return the complete voice catalog exposed by the installed Edge TTS service."""
    rows = await edge_tts.list_voices()
    voices = []
    for item in rows:
        short = str(item.get("ShortName") or "").strip()
        if not short:
            continue
        locale = str(item.get("Locale") or "")
        friendly = str(item.get("FriendlyName") or short)
        gender = str(item.get("Gender") or "")
        voices.append({
            "id": short,
            "name": friendly[:120],
            "author": "",
            "description": "Edge TTS · " + locale + ((" · " + gender) if gender else ""),
            "tags": [x for x in (locale, gender) if x]
        })
    return voices

async def fish_voices(request):
    if not _fish_key():
        try:
            voices = await _edge_voice_library()
            _log("system", "SUCCESS", f"Loaded complete Edge TTS voice library · {len(voices)} voices")
            return JSONResponse({"ok": True, "enabled": False, "provider": "edge", "voices": voices,
                                 "message": "Showing the complete free Edge TTS voice library."})
        except Exception as exc:
            _log("system", "ERROR", f"Edge TTS voice catalog failed: {type(exc).__name__}: {exc}")
            return JSONResponse({"ok": False, "enabled": False, "provider": "edge", "voices": [],
                                 "message": "Could not load the Edge TTS voice library."}, status_code=502)
    try:
        voices = []
        seen_ids = set()
        page_number = 1
        page_size = 100
        # Fish Audio paginates its public model directory; keep requesting pages
        # until the service returns a short/empty page, with a safety ceiling.
        while page_number <= 100:
            raw, _ = await asyncio.to_thread(
                _fish_request,
                FISH_API + f"/model?page_size={page_size}&page_number={page_number}&sort_by=task_count"
            )
            data = json.loads(raw.decode("utf-8"))
            items = data.get("items", [])
            for item in items:
                if item.get("type") != "svc" or item.get("dmca_taken_down") or item.get("visibility") not in (None, "public"):
                    continue
                model_id = str(item.get("_id", ""))
                if not model_id or model_id in seen_ids:
                    continue
                seen_ids.add(model_id)
                title = str(item.get("title") or "Unnamed voice").strip()
                author = (item.get("author") or {}).get("nickname", "")
                description = str(item.get("description") or item.get("voice_description") or "").strip()
                tags = item.get("tags") or item.get("languages") or []
                if isinstance(tags, str):
                    tags = [x.strip() for x in tags.split(",") if x.strip()]
                tags = [str(x)[:32] for x in tags[:8]]
                voices.append({
                    "id": model_id, "name": title[:100], "author": str(author)[:60],
                    "description": description[:240], "tags": tags
                })
            if len(items) < page_size:
                break
            page_number += 1
        _log("system", "SUCCESS", f"Fish Audio voice library loaded · {len(voices)} public voices")
        edge_voices = await _edge_voice_library()
        return JSONResponse({"ok": True, "enabled": True, "voices": voices, "edge_voices": edge_voices})
    except urllib.error.HTTPError as exc:
        detail = exc.read(500).decode("utf-8", "replace")
        _log("system", "ERROR", f"Fish Audio voice list HTTP {exc.code}: {detail}")
        return JSONResponse({"ok": False, "enabled": True, "voices": [], "message": f"Fish Audio voice list failed (HTTP {exc.code})."}, status_code=502)
    except Exception as exc:
        _log("system", "ERROR", f"Fish Audio voice list: {type(exc).__name__}: {exc}")
        try:
            voices = await _edge_voice_library()
            return JSONResponse({"ok": True, "enabled": False, "provider": "edge", "voices": voices,
                                 "message": "Fish Audio is unavailable; showing the complete Edge TTS library."})
        except Exception as edge_exc:
            _log("system", "ERROR", f"Edge TTS voice catalog failed: {type(edge_exc).__name__}: {edge_exc}")
            return JSONResponse({"ok": False, "enabled": True, "voices": [],
                                 "message": "Could not load voice libraries."}, status_code=502)

def _log(user, status, message, elapsed=None):
    stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    safe_user = str(user)[:40]
    safe_message = str(message)[:220]
    _RECENT.appendleft({"time": stamp, "user": safe_user, "status": status,
        "message": safe_message, "elapsed_ms": elapsed})
    # Persist operational events to the admin Server Logcat / Device Logs page.
    # Never store narration text, API keys, IP addresses, or request credentials.
    event_type = "voiceover_" + str(status).lower()
    detail = f"Voice Over · {safe_user} · {safe_message}"
    if elapsed is not None:
        detail += f" · {int(elapsed)}ms"
    try:
        asyncio.get_running_loop().create_task(asyncio.to_thread(
            db.add_device_log, "server", "voiceover", "AI Voice Over",
            event_type, detail[:1900], "/voiceover", "server", ""
        ))
    except RuntimeError:
        log.exception("Could not schedule persistent Voice Over log entry")
async def generate(request):
    user = request.session.get("member", "member")
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "message": "Invalid request body."}, status_code=400)
    text = str(data.get("text", "")).strip()
    voice = str(data.get("voice", "fil-PH-BlessicaNeural"))
    provider = str(data.get("provider", "edge"))
    rate = str(data.get("rate", "0%"))
    if not text:
        _log(user, "ERROR", "Generation rejected · empty script")
        return JSONResponse({"ok": False, "message": "Enter text to generate."}, status_code=400)
    if len(text) > 5000:
        _log(user, "ERROR", f"Generation rejected · script too long ({len(text)} characters)")
        return JSONResponse({"ok": False, "message": "Maximum 5,000 characters per generation."}, status_code=400)
    if provider not in {"edge", "fish"}:
        _log(user, "ERROR", "Generation rejected · unsupported provider")
        return JSONResponse({"ok": False, "message": "Choose a supported provider."}, status_code=400)
    if provider == "fish" and (not _fish_key() or not voice or len(voice) > 100):
        _log(user, "ERROR", "Generation rejected · Fish Audio unavailable or invalid voice selection")
        return JSONResponse({"ok": False, "message": "Fish Audio is not configured or the selected voice is invalid."}, status_code=400)
    if provider == "edge":
        try:
            available = {str(v.get("ShortName") or "") for v in await edge_tts.list_voices()}
        except Exception:
            available = set(VOICES)
        if voice not in available:
            _log(user, "ERROR", "Generation rejected · unsupported Edge TTS voice")
            return JSONResponse({"ok": False, "message": "Choose a supported voice."}, status_code=400)
    if rate not in {"-20%", "-10%", "0%", "+10%", "+20%"}:
        rate = "0%"
    now = time.monotonic()
    if now - _LAST.get(str(user), 0) < 3:
        _log(user, "ERROR", "Generation rate-limited · retry within 3 seconds")
        return JSONResponse({"ok": False, "message": "Please wait a moment before generating again."}, status_code=429)
    _LAST[str(user)] = now
    started, tmp = time.monotonic(), None
    voice_label = ("Fish Audio · " + voice) if provider == "fish" else VOICES[voice]
    _log(user, "RUNNING", f"Generating {len(text)} characters · {voice_label}")
    try:
        fd, tmp = tempfile.mkstemp(prefix="voiceover_", suffix=".mp3")
        os.close(fd)
        if provider == "fish":
            speed = {"-20%": 0.8, "-10%": 0.9, "0%": 1.0, "+10%": 1.1, "+20%": 1.2}[rate]
            raw, _ctype = await asyncio.to_thread(_fish_request, FISH_API + "/v1/tts", "POST", {
                "text": text, "reference_id": voice, "format": "mp3",
                "prosody": {"speed": speed, "volume": 0, "normalize_loudness": True},
                "chunk_length": 300
            }, 90)
            with open(tmp, "wb") as audio_file:
                audio_file.write(raw)
        else:
            edge_rate = "+0%" if rate == "0%" else rate
            await edge_tts.Communicate(text, voice, rate=edge_rate).save(tmp)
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
        return JSONResponse({"ok": False, "message": ("Fish Audio" if provider == "fish" else "Free TTS") + " generation failed: " + type(exc).__name__ + ": " + str(exc)[:180]}, status_code=502)
async def logs(request):
    return JSONResponse({"ok": True, "logs": list(_RECENT)[:60]})
