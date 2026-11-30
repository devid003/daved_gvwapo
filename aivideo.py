"""Free member AI Video (beta): text-to-video via Hugging Face Inference Providers (free monthly credits).

Set these env vars on the host:
  HF_TOKEN            - a free Hugging Face token with the "Inference Providers" permission (required)
  HF_VIDEO_MODEL      - optional, defaults to Wan-AI/Wan2.2-TI2V-5B
  HF_VIDEO_PROVIDER   - optional, defaults to "auto" (HF picks an available provider)
"""
import asyncio
import hashlib
import hmac
import json
import os
import re
import time
import uuid
from pathlib import Path

from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

ROOT = Path(__file__).parent / "static" / "aivideo"
MAX_STORAGE = 512 * 1024 * 1024          # 512 MB of finished clips per member
MAX_PROMPT = 500
HF_TOKEN = os.getenv("HF_TOKEN", "").strip()
HF_VIDEO_MODEL = os.getenv("HF_VIDEO_MODEL", "Wan-AI/Wan2.2-TI2V-5B").strip() or "Wan-AI/Wan2.2-TI2V-5B"
HF_VIDEO_PROVIDER = os.getenv("HF_VIDEO_PROVIDER", "auto").strip() or "auto"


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


def _generate(prompt: str, negative: str) -> bytes:
    """Blocking call to Hugging Face Inference Providers. Returns raw MP4 bytes."""
    from huggingface_hub import InferenceClient
    client = InferenceClient(provider=HF_VIDEO_PROVIDER, token=HF_TOKEN, timeout=600)
    kwargs = {"model": HF_VIDEO_MODEL}
    if negative:
        kwargs["negative_prompt"] = [negative]
    return client.text_to_video(prompt, **kwargs)


def _friendly_error(exc: Exception) -> str:
    text = str(exc).lower()
    if "401" in text or "403" in text or "authorization" in text or "token" in text:
        return "The Hugging Face token is missing or invalid. Ask the admin to set a valid HF_TOKEN."
    if "402" in text or "payment" in text or "credit" in text or "quota" in text or "insufficient" in text:
        return "The free monthly video credits are used up. Try again next month, or the admin can add credits."
    if "429" in text or "rate" in text or "too many" in text:
        return "The video service is busy (rate limited). Wait a few minutes and try again."
    if "timeout" in text or "timed out" in text:
        return "The video took too long and timed out. Try a shorter, simpler prompt."
    return f"Video generation failed: {str(exc)[:200]}"


def _run_job(job_id: str, folder: Path, prompt: str, negative: str):
    started = time.time()

    def update(values):
        try:
            current = json.loads(_job_path(folder, job_id).read_text(encoding="utf-8"))
            current.update(values)
            _save_job(folder, job_id, current)
        except Exception:
            pass

    try:
        update({"stage": "generating", "percent": 5,
                "message": "Generating your video on Hugging Face... this can take 1-5 minutes."})
        data = _generate(prompt, negative)
        if not isinstance(data, (bytes, bytearray)) or len(data) < 1000:
            raise RuntimeError("The video service returned no usable video.")
        name = f"vid_{uuid.uuid4().hex[:12]}.mp4"
        (folder / name).write_bytes(bytes(data))
        update({"ok": True, "done": True, "stage": "done", "percent": 100,
                "took": round(time.time() - started, 1),
                "video": {"name": name, "url": f"/watch/aivideo/file/{name}",
                          "size": (folder / name).stat().st_size},
                "message": "Done! Your AI video is ready."})
    except Exception as exc:
        update({"ok": False, "done": True, "stage": "error", "message": _friendly_error(exc)})


async def create_video(request):
    username = request.session.get("member")
    if not username:
        return JSONResponse({"ok": False, "message": "Mag-login muna sa member account."}, status_code=401)
    form = await request.form()
    expected = request.session.get("csrf", "")
    supplied = str(form.get("csrf", ""))
    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        return JSONResponse({"ok": False, "message": "Session expired. Reload /watch and try again."}, status_code=400)
    if not HF_TOKEN:
        return JSONResponse({"ok": False, "message": "AI Video isn't set up yet - the admin needs to add a free "
                                                     "Hugging Face token (HF_TOKEN) on the server."}, status_code=503)
    prompt = str(form.get("prompt", "")).strip()
    if len(prompt) < 3:
        return JSONResponse({"ok": False, "message": "Type what you want the video to show."}, status_code=400)
    prompt = prompt[:MAX_PROMPT]
    negative = str(form.get("negative", "")).strip()[:MAX_PROMPT]
    folder = _user_dir(username)
    if _storage_used(folder) >= MAX_STORAGE:
        return JSONResponse({"ok": False, "message": "Naabot na ang storage limit. I-download at burahin ang lumang videos."},
                            status_code=507)
    job_id = uuid.uuid4().hex
    _save_job(folder, job_id, {"done": False, "ok": True, "stage": "queued", "percent": 1,
                               "message": "Queued..."})
    asyncio.create_task(asyncio.to_thread(_run_job, job_id, folder, prompt, negative))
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
