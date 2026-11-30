# Vercel Migration — Web App Readiness

## Current decision

Do not deploy the current `app.py` directly as a Vercel Function yet. The current Starlette application is not web-only and has several persistent-process assumptions. A thin `api/index.py` wrapper around `app:app` would not solve those problems.

## What the source currently does

- `app.py` imports `discord_bot` and Discord extensions at module import time: music, security, bot status, upload reports, tickets, prompt commands, name history, anti-nuke, and daily-word jobs.
- The Starlette lifespan initializes the database, seeds prompt niches, approves configured guild IDs, loads upload-report settings, and optionally starts the Discord Gateway task.
- The web templates use `discord_bot.bot` to display bot readiness, name, and latency.
- A number of dashboard and member routes call Discord functionality directly; those routes need an explicit worker/API boundary before the bot can live in a separate process.
- The app mounts `/static` from the repository filesystem and loads templates from the local `templates` directory.
- The application requires `ADMIN_PASSWORD` at import time and creates a random `SECRET_KEY` when one is not configured.
- The existing `render.yaml` runs a persistent Uvicorn process. This is compatible with the current architecture and must remain unchanged during the migration.

## Vercel blockers to resolve

1. **Import boundary:** create a web-only application module that does not import or instantiate the Discord Gateway or Discord extension modules.
2. **Discord-dependent routes:** inventory each route that calls the bot, then replace direct in-process calls with durable database state/queue operations or a narrowly scoped worker API.
3. **Lifespan/startup:** make database initialization safe and idempotent for serverless cold starts; do not start loops, schedulers, or workers from web function startup.
4. **Session/security configuration:** require a stable `SECRET_KEY`, validate trusted host/proxy behavior, and review the `AdminPath` and `ADMIN_HOSTS` settings for the Vercel domain.
5. **Static assets/templates:** verify Vercel packaging and route handling for `static/` and `templates/`.
6. **Runtime constraints:** move long-running media generation and local-file workflows out of Vercel Functions before enabling Auto Clip/Auto Edit there.

## Safe migration order

- Keep Render as the production service and keep its existing startup command.
- Keep the dedicated Discord worker branch isolated until it has been tested with staging credentials.
- Build and test a separate web-only ASGI app; do not route production traffic to it yet.
- Add durable job records and object storage before moving media workflows.
- Test the Vercel preview deployment against a staging database and non-production credentials.
- Switch traffic only after login, sessions, dashboard routes, public/member flows, and Discord-worker interactions pass regression tests.

## Current status

This document records source-backed blockers and the safe migration sequence. It does not claim that a Vercel deployment is ready. No production environment variables, Render settings, database schema, or live traffic have been changed.
