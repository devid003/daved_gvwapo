"""Serverless-safe web-only scaffold.

This module deliberately does not import app.py, discord_bot, or feature modules.
It is a small isolated entry point for validating Vercel's Python ASGI runtime.
It is NOT yet a replacement for the production Starlette dashboard.
"""
from __future__ import annotations

import os
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route


async def health(request):
    return JSONResponse({
        "ok": True,
        "service": "web-only-scaffold",
        "mode": "serverless",
        "discord_loaded": False,
        "production_ready": False,
    })


async def readiness(request):
    # Never expose secret values. These are presence checks only.
    required = ("ADMIN_PASSWORD", "SECRET_KEY", "DATABASE_URL")
    missing = [name for name in required if not os.getenv(name, "").strip()]
    return JSONResponse({
        "ok": not missing,
        "service": "web-only-scaffold",
        "missing_environment": missing,
        "note": "This scaffold does not yet serve the existing dashboard routes.",
    }, status_code=200 if not missing else 503)


app = Starlette(
    debug=False,
    routes=[
        Route("/", health, methods=["GET"]),
        Route("/health", health, methods=["GET"]),
        Route("/ready", readiness, methods=["GET"]),
    ],
)
