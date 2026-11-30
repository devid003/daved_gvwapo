"""Member AI Video (beta): text-to-video using each member's OWN Monid key.

Monid is a universal AI gateway (monid.ai). The same key members already use for
ChatGPT images and Auto edit also runs text-to-video models (Gemini Omni Flash,
Seedance, Kling, Hailuo). Each member pastes their own Monid key and the clip is
paid from their own Monid balance - so there is no shared pool to run dry.

All the Monid plumbing (submit a run, wait, download the file) is reused from
autoedit.py so this stays in sync with Auto edit.
"""
import asyncio
import hashlib
import json
import hmac
import os
import re
import time
import uuid
from pathlib import Path

from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

import autoedit

ROOT = Path(__file__).parent / "static" / "aivideo"
MAX_STORAGE = 512 * 1024 * 1024          # 512 MB of finished clips per member
MAX_PROMPT = 2000
DEFAULT_MODEL = "seedance-2.5"


def t2v_models() -> list:
    """The text-to-video models Monid offers, in display order."""
    out = []
    for k in autoedit.CLIP_ORDER:
        m = autoedit.CLIPS.get(k) or {}
        if m.get("t2v"):
            out.append({"key": k, "label": m.get("label", k), "note": m.get("note", "")})
    return out


def _model_keys() -> set:
    return {m["key"] for m in t2v_models()}


def _user_dir(username: str) -> Path:
    key = hashlib.sha256(username.encode("utf-8")).hexdigest()[:24]
    path = ROOT / key
    path.mkdir(parents=True, exist_ok=True)
    return path


def _job_path(folder: Path, job_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise ValueError("Invalid job ID.")
    return folder / f"job_{job_id}.json"


def _save_job(folder: Path, job_id: str, data: dict) -> None:
    path = _job_path(folder, job_id)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(temp, path)


def _storage_used(folder: Path) -> int:
    if not folder.exists():
        return 0
    total = 0
    for p in folder.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


async def _run_job(job_id: str, folder: Path, prompt: str, model_key: str, secs: int, shape: str, key: str):
    started = time.time()
    model = autoedit.CLIPS.get(model_key) or {}
    label = model.get("label", model_key)

    def update(values):
        try:
            current = json.loads(_job_path(folder, job_id).read_text(encoding="utf-8"))
            current.update(values)
            _save_job(folder, job_id, current)
        except Exception:
            pass

    try:
        update({"stage": "generating", "percent": 5,
                "message": f"Making your video with {label}... this can take 1-4 minutes."})
        endpoint, schema = await autoedit.clip_endpoint(key, model, words_only=True)
        inp = autoedit.clip_input(model_key, prompt, "", "", secs, shape, schema)
        try:
            run = await autoedit.monid_run(key, model["provider"], endpoint, inp,
                                           "making the video", wait=1800)
        except autoedit.ProviderError as e:
            raise RuntimeError(autoedit._clip_why(label, e))
        data = await autoedit.monid_media(run, "video")
        if not isinstance(data, (bytes, bytearray)) or len(data) < 2000:
            raise RuntimeError(f"{label} sent back an empty video. Try another model or a simpler prompt.")
        name = f"vid_{uuid.uuid4().hex[:12]}.mp4"
        (folder / name).write_bytes(bytes(data))
        update({"ok": True, "done": True, "stage": "done", "percent": 100,
                "took": round(time.time() - started, 1),
                "video": {"name": name, "url": f"/watch/aivideo/file/{name}",
                          "size": (folder / name).stat().st_size},
                "message": "Done! Your AI video is ready."})
    except autoedit.MemberStop as e:
        update({"ok": False, "done": True, "stage": "error", "message": str(e)})
    except autoedit.Stop as e:
        update({"ok": False, "done": True, "stage": "error", "message": str(e)})
    except Exception as e:
        update({"ok": False, "done": True, "stage": "error", "message": str(e)[:300] or "Video generation failed."})


async def create_video(request):
    username = request.session.get("member")
    if not username:
        return JSONResponse({"ok": False, "message": "Mag-login muna sa member account."}, status_code=401)
    form = await request.form()
    expected = request.session.get("csrf", "")
    supplied = str(form.get("csrf", ""))
    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        return JSONResponse({"ok": False, "message": "Session expired. Reload /watch and try again."}, status_code=400)

    key = str(form.get("apikey", "")).strip()
    if not autoedit.good_key(key):
        return JSONResponse({"ok": False, "message": "Paste your Monid key first (it starts with monid_). "
                                                     "It's the same key as your images and Auto edit."},
                            status_code=400)
    model_key = str(form.get("model", "")).strip()
    if model_key not in _model_keys():
        model_key = DEFAULT_MODEL
    try:
        secs = int(float(form.get("sec", "5")))
    except (TypeError, ValueError):
        secs = 5
    secs = 5 if secs < 3 else (10 if secs > 10 else secs)
    shape = str(form.get("shape", "9:16")).strip()
    if shape not in ("9:16", "16:9"):
        shape = "9:16"

    prompt = str(form.get("prompt", "")).strip()
    if len(prompt) < 3:
        return JSONResponse({"ok": False, "message": "Type what you want the video to show."}, status_code=400)
    prompt = prompt[:MAX_PROMPT]

    folder = _user_dir(username)
    if _storage_used(folder) >= MAX_STORAGE:
        return JSONResponse({"ok": False, "message": "Naabot na ang storage limit. I-download at burahin ang lumang videos."},
                            status_code=507)
    job_id = uuid.uuid4().hex
    _save_job(folder, job_id, {"done": False, "ok": True, "stage": "queued", "percent": 1,
                               "message": "Queued..."})
    asyncio.create_task(_run_job(job_id, folder, prompt, model_key, secs, shape, key))
    return JSONResponse({"ok": True, "job_id": job_id, "message": "Generation started."})


async def job_status(request):
    username = request.session.get("member")
    if not username:
        return JSONResponse({"ok": False, "message": "Mag-login muna."}, status_code=401)
    job_id = request.path_params.get("job_id", "")
    try:
        job = json.loads(_job_path(_user_dir(username), job_id).read_text(encoding="utf-8"))
    except (ValueError, OSError, json.JSONDecodeError):
        return JSONResponse({"ok": False, "message": "Job not found."}, status_code=404)
    return JSONResponse(job)


async def get_video(request):
    username = request.session.get("member")
    if not username:
        return JSONResponse({"ok": False}, status_code=401)
    name = request.path_params.get("filename", "")
    if not re.fullmatch(r"vid_[a-f0-9]{12}\.mp4", name):
        return JSONResponse({"ok": False}, status_code=404)
    path = _user_dir(username) / name
    if not path.is_file():
        return JSONResponse({"ok": False, "message": "File not found."}, status_code=404)
    return FileResponse(path, media_type="video/mp4", filename=name,
                        headers={"Cache-Control": "private, no-store"})


async def delete_video(request):
    username = request.session.get("member")
    if not username:
        return JSONResponse({"ok": False}, status_code=401)
    expected = request.session.get("csrf", "")
    supplied = request.headers.get("x-csrf-token", "")
    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        return JSONResponse({"ok": False, "message": "Bad CSRF token."}, status_code=400)
    name = request.path_params.get("filename", "")
    if not re.fullmatch(r"vid_[a-f0-9]{12}\.mp4", name):
        return JSONResponse({"ok": False}, status_code=404)
    (_user_dir(username) / name).unlink(missing_ok=True)
    return JSONResponse({"ok": True})


def routes():
    return [
        Route("/watch/aivideo/create", create_video, methods=["POST"]),
        Route("/watch/aivideo/file/{filename}", get_video),
        Route("/watch/aivideo/status/{job_id}", job_status),
        Route("/watch/aivideo/delete/{filename}", delete_video, methods=["POST"]),
    ]
