"""Free member Auto Clip beta: split a source video into clean, watermark-free MP4 clips."""
import asyncio
import hashlib
import json
import tempfile
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import imageio_ffmpeg
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

ROOT = Path(__file__).parent / "static" / "autoclip"
MAX_STORAGE = 1024 * 1024 * 1024
MAX_UPLOAD = 1024 * 1024 * 1024
MAX_SOURCE_SECONDS = 600
ALLOWED = {".mp4", ".mov", ".m4v", ".mkv", ".webm"}
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()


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


def _storage_used(folder: Path | None = None) -> int:
    base = folder if folder is not None else ROOT
    if not base.exists():
        return 0
    total = 0
    for p in base.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def _duration(path: Path) -> float:
    p = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)], capture_output=True,
                       text=True, timeout=45)
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", p.stderr or "")
    if not match:
        raise ValueError("Hindi mabasa ang video duration o unsupported ang file.")
    h, m, s = match.groups()
    return int(h) * 3600 + int(m) * 60 + float(s)


def _audio_activity(source: Path, duration: float) -> list:
    """Return speech-like active intervals using FFmpeg silence detection (no external API/model)."""
    try:
        scan = subprocess.run(
            [FFMPEG, "-hide_banner", "-i", str(source), "-vn", "-af",
             "silencedetect=noise=-35dB:d=0.35", "-f", "null", "-"],
            capture_output=True, text=True, timeout=150
        )
    except Exception:
        return [(0.0, duration)]
    log = scan.stderr or ""
    silences = []
    for match in re.finditer(r"silence_start:\s*([0-9]+(?:\.[0-9]+)?)", log):
        silences.append((float(match.group(1)), None))
    ends = [float(x) for x in re.findall(r"silence_end:\s*([0-9]+(?:\.[0-9]+)?)", log)]
    intervals = []
    cursor = 0.0
    for index, (start, _) in enumerate(silences):
        if start > cursor:
            intervals.append((cursor, min(start, duration)))
        if index < len(ends):
            cursor = max(cursor, ends[index])
        else:
            cursor = start
    if cursor < duration:
        intervals.append((cursor, duration))
    return [(s, e) for s, e in intervals if e - s >= 0.25]


def _highlight_starts(source: Path, duration: float, clip_seconds: int, max_clips: int = 3) -> list:
    """Rank windows using speech-like audio activity plus visual scene changes, and return the
    best up-to-max_clips non-overlapping start times.

    Lightweight, local heuristic: it is not an AI semantic/viral-moment classifier.
    """
    scan = subprocess.run(
        [FFMPEG, "-hide_banner", "-i", str(source), "-an",
         "-vf", "select='gt(scene,0.22)',showinfo", "-vsync", "vfr",
         "-f", "null", "-"],
        capture_output=True, text=True, timeout=150
    )
    cuts = [float(x) for x in re.findall(r"pts_time:([0-9]+(?:\.[0-9]+)?)", scan.stderr or "")]
    active = _audio_activity(source, duration)
    length = min(float(clip_seconds), duration)
    if duration <= length:
        return [0.0]

    def overlap(start, end, intervals):
        return sum(max(0.0, min(end, b) - max(start, a)) for a, b in intervals)

    step = max(1.5, min(3.0, length / 8.0))
    candidates = []
    start = 0.0
    while start + length <= duration + 0.01:
        end = start + length
        speech = overlap(start, end, active)
        speech_ratio = min(1.0, speech / max(length, 0.1))
        cut_count = sum(1 for t in cuts if start <= t <= end)
        center_cuts = sum(1.0 for t in cuts if start + length * 0.25 <= t <= start + length * 0.75)
        # Favor sustained speech and some visual activity; heavily penalize mostly silent windows.
        score = speech_ratio * 7.0 + min(cut_count, 12) * 0.12 + min(center_cuts, 6) * 0.10
        candidates.append((score, speech_ratio, start))
        start += step

    ranked = sorted(candidates, key=lambda item: (item[0], item[1], -item[2]), reverse=True)

    def pick(min_speech: float) -> list:
        out = []
        for score, speech_ratio, start in ranked:
            if speech_ratio < min_speech:
                continue
            # No overlap: keep each chosen clip at least a full clip-length from the others.
            if all(abs(start - picked) >= length for picked in out):
                out.append(start)
            if len(out) >= max_clips:
                break
        return out

    # Prefer windows with real speech; only fall back to quieter windows if there aren't enough.
    chosen = pick(0.12)
    if len(chosen) < max_clips:
        for start in pick(0.0):
            if all(abs(start - picked) >= length for picked in chosen):
                chosen.append(start)
            if len(chosen) >= max_clips:
                break
    if not chosen:
        chosen = [max(0.0, (duration - length) / 2)]
    return sorted(chosen)


def _process(source: Path, folder: Path, orientation: str, clip_seconds: int, clip_count: int = 3, progress=None) -> list:
    duration = _duration(source)
    if duration <= 0 or duration > MAX_SOURCE_SECONDS:
        raise ValueError("Hanggang 10 minutes lang ang source video sa free beta.")
    width, height = (1080, 1920) if orientation == "portrait" else ((1080, 1080) if orientation == "square" else (1920, 1080))
    if progress:
        progress({"stage": "scanning", "current": 0, "total": clip_count, "percent": 3})
    starts = _highlight_starts(source, duration, clip_seconds, max_clips=clip_count)
    outputs = []
    total = len(starts)
    for index, start in enumerate(starts, 1):
        length = min(float(clip_seconds), duration - start)
        if length < 3:
            continue
        name = f"clip_{uuid.uuid4().hex[:12]}.mp4"
        target = folder / name
        vf = (f"scale={width}:{height}:force_original_aspect_ratio=increase,"
              f"crop={width}:{height},format=yuv420p")
        cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
               "-ss", f"{start:.3f}", "-i", str(source), "-t", f"{length:.3f}",
               "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
               "-threads", "2", "-c:a", "aac", "-b:a", "160k",
               "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", str(target)]
        if progress:
            progress({"stage": "processing", "current": index, "total": total, "percent": int(((index - 1) / total) * 90) + 5})
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as errfile:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errfile,
                                    text=True, bufsize=1)
            try:
                for line in proc.stdout:
                    if not progress:
                        continue
                    key, sep, value = line.strip().partition("=")
                    if sep and key == "out_time_ms":
                        try:
                            elapsed = int(value) / 1000000
                            clip_pct = min(99.0, max(0.0, elapsed / max(length, 0.1) * 100))
                            overall = 5 + ((index - 1 + clip_pct / 100) / total) * 90
                            progress({"stage": "processing", "current": index, "total": total,
                                      "percent": round(overall, 1)})
                        except ValueError:
                            pass
                code = proc.wait(timeout=600)
            except Exception:
                proc.kill()
                proc.wait()
                raise
            errfile.seek(0)
            error_text = errfile.read()
        if code != 0 or not target.exists() or target.stat().st_size == 0:
            target.unlink(missing_ok=True)
            raise RuntimeError((error_text or "FFmpeg export failed")[-700:])
        outputs.append({"name": name, "url": f"/watch/autoclip/file/{name}",
                        "seconds": round(length, 1), "size": target.stat().st_size,
                        "start_seconds": round(start, 1)})
        if progress:
            progress({"stage": "processing", "current": index, "total": total,
                      "percent": round(5 + index / total * 90, 1)})
        if _storage_used(folder) > MAX_STORAGE:
            for item in outputs:
                (folder / item["name"]).unlink(missing_ok=True)
            raise ValueError("Naabot na ang 1 GB storage cap. I-download at burahin muna ang lumang clips.")
    return outputs


def _run_job(job_id: str, source: Path, folder: Path, orientation: str, clip_seconds: int, clip_count: int = 3):
    try:
        def update(values):
            try:
                current = json.loads(_job_path(folder, job_id).read_text(encoding="utf-8"))
                current.update(values)
                _save_job(folder, job_id, current)
            except Exception:
                pass
        update({"stage": "processing", "percent": 1})
        clips = _process(source, folder, orientation, clip_seconds, clip_count, progress=update)
        update({"ok": True, "done": True, "stage": "done", "percent": 100,
                "clips": clips,
                "message": f"Tapos na! {len(clips)} clip(s) ang nagawa. Walang watermark."})
    except Exception as exc:
        try:
            update({"ok": False, "done": True, "stage": "error",
                    "message": f"Processing failed: {str(exc)[:400]}"})
        except Exception:
            pass
    finally:
        source.unlink(missing_ok=True)


async def create_clips(request):
    username = request.session.get("member")
    if not username:
        return JSONResponse({"ok": False, "message": "Mag-login muna sa member account."}, status_code=401)
    form = await request.form()
    expected = request.session.get("csrf", "")
    supplied = str(form.get("csrf", ""))
    import hmac
    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        return JSONResponse({"ok": False, "message": "Session expired. Reload /watch and try again."}, status_code=400)
    upload = form.get("video")
    if not upload or not getattr(upload, "filename", ""):
        return JSONResponse({"ok": False, "message": "Pumili muna ng video."}, status_code=400)
    suffix = Path(upload.filename).suffix.lower()
    if suffix not in ALLOWED:
        return JSONResponse({"ok": False, "message": "MP4, MOV, M4V, MKV, o WEBM lang ang supported."}, status_code=400)
    orientation = str(form.get("orientation", "portrait"))
    if orientation not in ("portrait", "landscape", "square"):
        orientation = "portrait"
    try:
        clip_seconds = int(form.get("clip_seconds", "30"))
    except (TypeError, ValueError):
        clip_seconds = 30
    if clip_seconds not in (15, 30, 45, 60):
        clip_seconds = 30
    try:
        clip_count = int(form.get("clip_count", "3"))
    except (TypeError, ValueError):
        clip_count = 3
    clip_count = max(1, min(10, clip_count))
    if _storage_used(_user_dir(username)) >= MAX_STORAGE:
        return JSONResponse({"ok": False, "message": "Naabot na ang 1 GB storage limit."}, status_code=507)
    folder = _user_dir(username)
    source = folder / f"source_{uuid.uuid4().hex}{suffix}"
    size = 0
    try:
        with source.open("wb") as out:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_UPLOAD:
                    raise ValueError("Maximum upload size ay 1 GB kahit free beta.")
                if _storage_used(folder) + len(chunk) > MAX_STORAGE:
                    raise ValueError("Kulang na ang available space sa 1 GB storage cap.")
                out.write(chunk)
        if size == 0:
            raise ValueError("Empty o invalid ang video file.")
        job_id = uuid.uuid4().hex
        _save_job(folder, job_id, {"done": False, "ok": True, "stage": "queued",
                                   "current": 0, "total": 0, "percent": 0})
        asyncio.create_task(asyncio.to_thread(_run_job, job_id, source, folder, orientation, clip_seconds, clip_count))
        return JSONResponse({"ok": True, "job_id": job_id, "message": "Upload complete. Processing started."})
    except ValueError as exc:
        source.unlink(missing_ok=True)
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=400)
    except Exception as exc:
        source.unlink(missing_ok=True)
        return JSONResponse({"ok": False, "message": f"Upload failed: {str(exc)[:400]}"}, status_code=500)


async def job_status(request):
    username = request.session.get("member")
    if not username:
        return JSONResponse({"ok": False, "message": "Mag-login muna."}, status_code=401)
    job_id = request.path_params.get("job_id", "")
    try:
        path = _job_path(_user_dir(username), job_id)
        job = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError, json.JSONDecodeError):
        return JSONResponse({"ok": False, "message": "Processing job not found. Pakisubukang muli."}, status_code=404)
    return JSONResponse(job)


async def get_clip(request):
    username = request.session.get("member")
    if not username:
        return JSONResponse({"ok": False}, status_code=401)
    name = request.path_params.get("filename", "")
    if not re.fullmatch(r"clip_[a-f0-9]{12}\.mp4", name):
        return JSONResponse({"ok": False}, status_code=404)
    path = _user_dir(username) / name
    if not path.is_file():
        return JSONResponse({"ok": False, "message": "File not found."}, status_code=404)
    return FileResponse(path, media_type="video/mp4", filename=name,
                        headers={"Cache-Control": "private, no-store"})


async def delete_clip(request):
    username = request.session.get("member")
    if not username:
        return JSONResponse({"ok": False}, status_code=401)
    import hmac
    expected = request.session.get("csrf", "")
    supplied = request.headers.get("x-csrf-token", "")
    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        return JSONResponse({"ok": False, "message": "Bad CSRF token."}, status_code=400)
    name = request.path_params.get("filename", "")
    if not re.fullmatch(r"clip_[a-f0-9]{12}\.mp4", name):
        return JSONResponse({"ok": False}, status_code=404)
    path = _user_dir(username) / name
    path.unlink(missing_ok=True)
    return JSONResponse({"ok": True})


def routes():
    return [
        Route("/watch/autoclip/create", create_clips, methods=["POST"]),
        Route("/watch/autoclip/file/{filename}", get_clip),
        Route("/watch/autoclip/status/{job_id}", job_status),
        Route("/watch/autoclip/delete/{filename}", delete_clip, methods=["POST"]),
    ]
