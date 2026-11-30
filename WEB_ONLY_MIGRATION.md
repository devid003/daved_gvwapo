# Web-only scaffold (migration Step 3)

This is an isolated serverless entrypoint. It intentionally does not import the
legacy `app.py`, Discord bot, Discord extension modules, Auto Clip, Auto Edit,
or local media-processing code.

## Current endpoints

- `/`: requires an authenticated admin session; currently shows a temporary
  authentication checkpoint, not the full dashboard.
- `/login` (GET/POST): self-contained admin login page with CSRF protection,
  constant-time password comparison, and a per-instance five-minute attempt
  limit. Login fails closed unless both `ADMIN_PASSWORD` and a stable
  `SECRET_KEY` are configured.
- `/logout` (POST): authenticated logout with CSRF validation.
- `/health`: process health; confirms the web-only module loaded.
- `/ready`: checks whether `ADMIN_PASSWORD`, `SECRET_KEY`, and
  `DATABASE_URL` are present. It never returns their values.

## Important limitation

This is a migration scaffold, **not** the replacement dashboard. Existing
routes, login/session behavior, templates, static assets, database operations,
and worker-backed actions have not yet been migrated. Do not point the production
domain to this app and do not set production traffic to this entrypoint.

## Vercel preview preparation

Vercel's Python runtime can load ASGI applications exported as an `app` object
from Python function entrypoints. This repo currently contains the legacy
root-level `app.py`, so the first preview should be configured as a separate
Vercel project rooted at a dedicated migration directory/repository layout,
or use an explicit entrypoint configuration after validating it with the
Vercel CLI. Avoid changing the existing production project settings at this
stage.

## Required next work

1. Move only web-safe handlers and templates into a web-only package.
2. Replace every direct Discord call with a durable queue/worker boundary.
3. Move media uploads and generated files to object storage.
4. Test sessions, admin path middleware, host restrictions, and Neon access.
5. Add route-by-route regression tests before any traffic cutover.
