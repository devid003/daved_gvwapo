"""Isolated serverless web app: health checks and first admin-auth slice.

This app intentionally does not import app.py, discord_bot, or feature modules.
It is not yet a replacement for the production dashboard.
"""
from __future__ import annotations

import hmac
import os
import secrets
import time
from collections import defaultdict, deque

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Route

# Auth is disabled unless the operator supplies a stable signing key and password.
_SECRET_KEY = os.getenv("SECRET_KEY", "").strip() or secrets.token_urlsafe(48)
_ATTEMPTS: dict[str, deque[float]] = defaultdict(deque)


def _csrf(request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(24)
        request.session["csrf"] = token
    return token


def _valid_csrf(request, form) -> bool:
    expected = str(request.session.get("csrf", ""))
    supplied = str(form.get("csrf", ""))
    return bool(expected and supplied and hmac.compare_digest(expected, supplied))


def _login_page(csrf: str, error: str = "", status: int = 200) -> HTMLResponse:
    from html import escape

    message = f'<p class="error" role="alert">{escape(error)}</p>' if error else ""
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Owner Login</title><style>
*{{box-sizing:border-box}}body{{margin:0;min-height:100vh;display:grid;place-items:center;
background:#0b1020;color:#eef3ff;font:16px system-ui;padding:20px}}
main{{width:min(390px,100%);padding:30px;background:#151d32;border:1px solid #34415f;
border-radius:18px}}h1{{margin:0 0 6px;font-size:24px}}p{{color:#aebbd4}}
label{{display:block;margin:22px 0 8px}}input{{width:100%;padding:13px;border-radius:9px;
border:1px solid #465675;background:#0b1020;color:white;font:inherit}}
button{{width:100%;margin-top:16px;padding:13px;border:0;border-radius:9px;
background:#3157d5;color:white;font:600 16px system-ui;cursor:pointer}}
.error{{color:#ff9b9b;margin:14px 0 0}}
</style></head><body><main><h1>Owner panel</h1><p>Sign in to continue.</p>
<form method="post" action="/login"><input type="hidden" name="csrf" value="{escape(csrf, quote=True)}">
<label for="password">Admin password</label><input id="password" type="password" name="password"
autocomplete="current-password" required autofocus><button type="submit">Log in</button></form>
{message}</main></body></html>"""
    return HTMLResponse(page, status_code=status, headers={"Cache-Control": "no-store"})


async def health(request):
    return JSONResponse({
        "ok": True, "service": "web-only-scaffold", "mode": "serverless",
        "discord_loaded": False, "production_ready": False,
    })


async def readiness(request):
    # This checkpoint does not connect to PostgreSQL. Do not require or expose
    # the production DATABASE_URL until database-backed routes are migrated.
    required = ("ADMIN_PASSWORD", "SECRET_KEY")
    missing = [name for name in required if not os.getenv(name, "").strip()]
    return JSONResponse({
        "ok": not missing, "service": "web-only-scaffold",
        "missing_environment": missing,
        "note": "Login checkpoint only; dashboard and database routes are not migrated.",
    }, status_code=200 if not missing else 503)


async def login(request):
    password = os.getenv("ADMIN_PASSWORD", "")
    stable_secret = os.getenv("SECRET_KEY", "").strip()
    if not password or not stable_secret:
        return PlainTextResponse(
            "Admin login is not configured. Set ADMIN_PASSWORD and a stable SECRET_KEY.",
            status_code=503,
        )
    if request.method == "GET":
        return _login_page(_csrf(request))

    form = await request.form()
    if not _valid_csrf(request, form):
        return _login_page(_csrf(request), "Your session expired. Reload and try again.", 400)

    client = request.client.host if request.client else "unknown"
    now = time.time()
    attempts = _ATTEMPTS[client]
    while attempts and now - attempts[0] > 300:
        attempts.popleft()
    if len(attempts) >= 10:
        return _login_page(_csrf(request), "Too many attempts. Wait 5 minutes.", 429)

    supplied = str(form.get("password", ""))
    if not hmac.compare_digest(supplied.encode(), password.encode()):
        attempts.append(now)
        return _login_page(_csrf(request), "Wrong password.", 401)

    attempts.clear()
    request.session.clear()
    request.session["auth"] = True
    _csrf(request)
    return RedirectResponse("/", status_code=303)


async def logout(request):
    if request.session.get("auth") is not True:
        return RedirectResponse("/login", status_code=303)
    form = await request.form()
    if not _valid_csrf(request, form):
        return PlainTextResponse("Bad CSRF token. Reload the page and try again.", status_code=400)
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


async def home(request):
    if request.session.get("auth") is not True:
        return RedirectResponse("/login", status_code=303)
    return HTMLResponse(
        '<main style="font:16px system-ui;padding:32px"><h1>Login verified</h1>'
        '<p>This is a temporary auth checkpoint, not the migrated dashboard yet.</p>'
        '<form method="post" action="/logout"><input type="hidden" name="csrf" '
        f'value="{_csrf(request)}"><button>Log out</button></form></main>',
        headers={"Cache-Control": "no-store"},
    )



class VercelPathMiddleware:
    """Restore the original URL path after Vercel rewrites it to /api."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            from urllib.parse import parse_qsl, urlencode

            params = parse_qsl(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True)
            forwarded_path = next((value for key, value in params if key == "__path"), None)
            if forwarded_path is not None:
                path = "/" + forwarded_path.lstrip("/") if forwarded_path else "/"
                scope = dict(scope)
                scope["path"] = path
                scope["raw_path"] = path.encode("utf-8")
                remaining = [(key, value) for key, value in params if key != "__path"]
                scope["query_string"] = urlencode(remaining, doseq=True).encode("latin-1")
        await self.app(scope, receive, send)

app = Starlette(
    debug=False,
    routes=[
        Route("/", home, methods=["GET"]),
        Route("/login", login, methods=["GET", "POST"]),
        Route("/logout", logout, methods=["POST"]),
        Route("/health", health, methods=["GET"]),
        Route("/ready", readiness, methods=["GET"]),
    ],
    middleware=[Middleware(
        SessionMiddleware, secret_key=_SECRET_KEY, same_site="lax",
        https_only=True, max_age=60 * 60 * 12,
    )],
)
app = VercelPathMiddleware(app)
