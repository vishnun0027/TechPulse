# Operations

## Requirements

- Docker Engine with Compose v2.24 or later, on linux/amd64 or linux/arm64.
- About 1.5 GB of RAM. The embedding model takes about 500 MB in the worker, and Postgres, the app and the worker need the rest. A 1 vCPU / 2 GB VM is enough. The first analysis run downloads the model, about 420 MB, into the `hf-cache` volume.
- Outbound HTTPS to your feeds, your AI provider and your webhooks. Nothing needs to reach the server except your browser and digest link clicks, and those can come through Cloudflare Tunnel.

## Install

```bash
git clone https://github.com/vishnun0027/TechPulse.git ~/apps/techpulse && cd ~/apps/techpulse
cp .env.example .env
nano .env                     # set ADMIN_PASSWORD
./scripts/deploy.sh
```

`deploy.sh` creates `POSTGRES_PASSWORD` and `SECRET_KEY` in `.env` if they are missing, without printing them. It then builds the image, starts `db`, `app` and `worker`, and waits until both `/health` and the worker heartbeat report healthy. Migrations run when the app starts.

Then open the UI and follow the steps in the [README](../README.md#quick-start).

### Exposing the UI

The app listens on `127.0.0.1:8089` only. To use it from elsewhere, and to let digest links record feedback, publish it over HTTPS:

- **Cloudflare Tunnel**: route a hostname to `http://localhost:8089`. Consider adding Cloudflare Access in front of everything except `/articles/*` (digest links) and `/health`.
- **Reverse proxy** (Caddy, nginx): proxy to `127.0.0.1:8089` with TLS.

Then set **Settings → General → Public URL** to that address. Session cookies are marked Secure when the request arrives over HTTPS (the `X-Forwarded-Proto` header or Cloudflare's `CF-Visitor` header).

## Upgrading from TechPulse 1.x (Supabase)

Version 2 keeps its data in a bundled Postgres instead of Supabase, and is configured in the UI. Your existing `.env` keeps working: API keys, models, webhooks and limits in it are used as defaults until you save other values in the UI.

1. Add `ADMIN_PASSWORD` to `.env` on the server.
2. Deploy: push to `main` (the CD job runs `deploy.sh`), or run `git pull && ./scripts/deploy.sh` on the server. On the first deploy, `deploy.sh`:
   - copies the old Supabase `DATABASE_URL` to `LEGACY_DATABASE_URL` (compose points `DATABASE_URL` at the bundled database);
   - generates `POSTGRES_PASSWORD`, and keeps your `ENCRYPTION_KEY` as the secret key, so old digest links stay valid;
   - removes the old `redis`, `scheduler` and `api` containers (`--remove-orphans`);
   - imports your feeds, topics, display name, webhooks, analysed articles (with embeddings and their original IDs) and feedback from the old database. The old database is only read.
3. Open the UI and check the dashboard's Configuration panel.

If the import reports that the old database is unreachable over IPv6, your `DATABASE_URL` uses Supabase's direct host or its dedicated pooler. Both are IPv6-only, and Docker networks usually have no IPv6. In the Supabase dashboard open **Connect**, copy the **Session pooler** string (host `aws-0-<region>.pooler.supabase.com`, port 5432, user `postgres.<project-ref>`), fill in your database password, set it as `LEGACY_DATABASE_URL` in `.env`, then run:

```bash
docker compose up -d
docker compose exec app pulse import-legacy
```

Until an import succeeds, every deploy tries it again.

If the old database had more than one user, the import stops and lists them. Choose one:

```bash
docker compose exec app pulse import-legacy --user-id <uuid>
```

The import can be repeated safely; it skips anything already copied. Articles still waiting in the old Redis queue are not imported; they are collected again on the next run if they are still fresh. Once you are satisfied, remove `LEGACY_DATABASE_URL` from `.env`. You can then pause the Supabase project and delete the unused Redis volume (`docker volume ls`, then `docker volume rm <name>`).

**What changed**

| 1.x | 2.x |
|---|---|
| Supabase sign-in, multiple users, `pulse login` | One admin password for the web UI; the CLI runs on the server without signing in |
| `pulse filter show/set` | `pulse topics show/set`, or the Interests page |
| `pulse run summarize`, `run all`, `run hf-export` | `pulse run enrich`, `run pipeline`, `run export` |
| `pulse feeds health` | `pulse feeds list` (now with quality), or the Feeds page |
| `pulse run feedback-loop` | Not needed: source quality and your preferences are computed from feedback on every run |
| `pulse monitor`, `pulse tenants ...` | The dashboard and `pulse status` |
| Settings in `.env`, redeploy to change | Settings in the UI, applied to the next job |
| supercronic, Redis | The worker container |

## Day-to-day

| Task | How |
|---|---|
| See what happened | Dashboard, Runs, or `docker compose logs -f worker` |
| Run a job now | Dashboard → *Run now*, or `docker compose exec app pulse run pipeline` |
| See why an article was dropped | Articles → filter by *Rejected* |
| Re-analyse rejected or failed articles | Articles → *Analyse again* |
| Update | `git pull && ./scripts/deploy.sh` (or push to `main`) |
| Status from the shell | `docker compose exec app pulse status` |

`pulse run <job>` runs in the calling container and shares the same job lock as the worker. If a job is already running it exits with code 75 and does nothing.

## Backups

All state is in the `techpulse` schema of the `db` service. The `hf-cache` volume can always be downloaded again.

```bash
./scripts/backup.sh                     # writes backups/techpulse-YYYYMMDD-HHMMSS.dump, keeps the newest 14
KEEP=30 BACKUP_DIR=/mnt/backup ./scripts/backup.sh
```

Each dump is checked with `pg_restore --list` before it is kept. Schedule it with the host's cron:

```cron
30 3 * * * cd /home/me/apps/techpulse && ./scripts/backup.sh >> backups/backup.log 2>&1
```

Copy `backups/` off the machine, and keep a copy of `.env`: without the same `SECRET_KEY`, saved secrets cannot be decrypted. They would have to be entered again; everything else restores normally.

### Restore

```bash
./scripts/restore.sh backups/techpulse-20261222-033000.dump
```

It asks for confirmation. It then stops `app` and `worker`, replaces the `techpulse` schema with the dump, and starts them again.

## Monitoring

- `GET /health` returns 200 when the app and database are up, and 503 otherwise. Docker uses it as the app's health check.
- The worker writes a heartbeat every 15 seconds. `pulse worker-health` (the worker's Docker health check) fails when it is older than 2 minutes. The dashboard shows the worker in red after 90 seconds.
- With a Healthchecks ping key set (Settings → Monitoring), each scheduled job reports to its check, so a missed or failed run raises an alert. See [Configuration](configuration.md#monitoring).
- The dashboard lists configuration problems and AI usage over the last 24 hours.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Sign-in page says no password is configured | `ADMIN_PASSWORD` is unset. Add it to `.env`, then run `docker compose up -d`. |
| "Too many attempts" at sign-in | 10 failed attempts in 15 minutes from one IP. Wait, or restart `app`. |
| Worker shown red, jobs stay *queued* | The worker is down or stuck. Run `docker compose ps` and `docker compose logs worker`, then `docker compose restart worker`. |
| A setting shows *Unreadable* | It was encrypted with a different `SECRET_KEY`. Restore the old key, or enter the value again. |
| Collect fails: "None of N feeds could be read" | Network or DNS trouble on the host, or every feed is down. Check the Feeds page for each feed's error. |
| Everything is rejected | Check the reasons on the Articles page. "low score" means the delivery threshold is too high for your interests; "duplicate" means the duplicate similarity is too low. |
| Analyse fails with AI errors | Use *Test connection* on both providers. Check the dashboard's AI failure count; 401 or 403 means a bad key, 404 a wrong model name, and 429 a rate limit (lower *Parallel AI calls*). |
| No digest arrives | The pipeline only delivers articles scored *ready*. Check that Delivery has a channel (*Test connection* sends a test message) and that the last run of *Full pipeline* succeeded. |
| Digest buttons do not record anything | Set the Public URL, and make sure it reaches the app from the internet. |
| Import fails: "unreachable over IPv6" | Use the Supabase Session pooler URL; see [Upgrading](#upgrading-from-techpulse-1x-supabase). |
| App will not start: migration error | The log names the failed statement. Restore the last backup, or fix the database and redeploy. |
| Out of memory during analysis | The embedding model needs about 500 MB. Add swap or memory, or lower *Articles analysed per pipeline run*. |

Logs never contain API keys or webhook URLs. Set `LOG_LEVEL=DEBUG` in `.env` and run `docker compose up -d` for more detail.
