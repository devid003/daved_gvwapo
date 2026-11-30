"""Vercel ASGI entry point for the existing admin dashboard.

The Discord gateway is a persistent process and must run in bot_worker.py,
never inside a short-lived Vercel serverless function.
"""
import os
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# This module is the Vercel-only entry point: do not let a project environment
# variable accidentally start the Discord gateway in a serverless invocation.
os.environ["RUN_DISCORD_BOT"] = "false"

from app import app as dashboard_app  # noqa: E402


class VercelPathMiddleware:
    """Restore the browser's original path after the Vercel rewrite to /api."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            params = parse_qsl(
                scope.get("query_string", b"").decode("latin-1"),
                keep_blank_values=True,
            )
            forwarded_path = next(
                (value for key, value in params if key == "__path"), None
            )
            if forwarded_path is not None:
                path = "/" + forwarded_path.lstrip("/") if forwarded_path else "/"
                scope = dict(scope)
                scope["path"] = path
                scope["raw_path"] = path.encode("utf-8")
                scope["query_string"] = urlencode(
                    [(key, value) for key, value in params if key != "__path"],
                    doseq=True,
                ).encode("latin-1")
        await self.app(scope, receive, send)


app = VercelPathMiddleware(dashboard_app)

__all__ = ["app"]
