# Vercel Preview Scaffold

This folder contains an isolated, login-only preview application. It does not import the production `app.py` or Discord bot modules.

## Vercel setup

- Set the Vercel project Root Directory to `vercel-preview`.
- Use the Python preset.
- Keep the install command as `pip install -r requirements.txt`.
- `vercel.json` rewrites incoming paths to the ASGI function at `api/index.py`.

## Environment variables

Required for this checkpoint:

- `ADMIN_PASSWORD`
- `SECRET_KEY` (stable value; do not rotate between deployments)\n- `ADMIN_PATH` (a long, random, private URL path; do not reuse the previously exposed path)

This checkpoint does not connect to PostgreSQL. Do not add the production `DATABASE_URL` to this preview project until database-backed routes are migrated and isolated.

## Scope and limitations

This is a migration checkpoint, not a replacement for the production dashboard. It currently provides only `/`, `/login`, `/logout`, `/health`, and `/ready`. It does not include the existing dashboard, feature routes, Discord bot, background workers, or persistent media storage.

Keep the Render deployment as production until route parity, security review, and preview tests are complete. Do not switch the production domain or branch based on this checkpoint alone.
