"""Vercel ASGI entry point for the existing admin dashboard.

The Discord gateway must run in a separate persistent worker. Set
RUN_DISCORD_BOT=false in the Vercel project environment.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("RUN_DISCORD_BOT", "false")

from app import app  # noqa: E402

__all__ = ["app"]
