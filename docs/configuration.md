# Configuration

TechPulse has two kinds of configuration:

- **Environment variables** (`.env`): only what is needed before the database can be read. That is the database location, the secret key and the admin password.
- **Settings** (web UI → Settings and Interests): everything else. They are stored in the database, validated on save, and used by the next job without a restart.

## Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `POSTGRES_PASSWORD` | yes (Docker) | Password of the bundled Postgres. `deploy.sh` generates one if missing. |
| `SECRET_KEY` | yes | Encrypts secrets saved in the UI and signs sessions and digest links. `deploy.sh` generates one if missing. **Keep it stable**: if it changes, saved secrets have to be entered again and old digest links stop working. |
| `ADMIN_PASSWORD` | yes | Password for the web UI. Sign-in is refused while it is unset. Changing it signs out every session. |
| `API_TOKEN` | no | Enables `Authorization: Bearer <token>` for scripts calling the API. |
| `DATABASE_URL` | outside Docker | Postgres connection string. Inside Docker, compose sets it to the bundled database. |
| `PGPASSWORD` | outside Docker | Database password, if it is not in `DATABASE_URL`. Inside Docker, compose sets it from `POSTGRES_PASSWORD`. |
| `LOG_LEVEL`, `LOG_FORMAT` | no | `INFO` by default; `LOG_FORMAT=json` for structured logs. |
| `DEBUG` | no | `true` serves the interactive API docs at `/api/docs`. Leave off in production. |
| `DB_POOL_SIZE` | no | Connections per process (default 8). |
| `LEGACY_DATABASE_URL` | upgrade only | The 1.x Supabase database, read once by `pulse import-legacy`. |
| `ENCRYPTION_KEY` | upgrade only | The 1.x key. Used in place of `SECRET_KEY` when that is unset, and to decrypt webhooks during import. |
| `JWT_SECRET` | upgrade only | If 1.x had it set, digest links it sent were signed with it. Keep it to keep those links working. |

Generate secrets with `openssl rand -hex 32`. On a server, keep `.env` at mode 600 (`deploy.sh` sets this).

## How a setting's value is chosen

For each setting, the first of these that exists wins:

1. A value saved in the UI (badge **Saved here**).
2. An environment variable from the table below (badge **From .env**). This keeps a 1.x `.env` working with no changes.
3. The built-in default (badge **Default**).

*Reset to default* (or *Use .env or default* for secrets) deletes the saved value, so the next source applies.

Secrets (marked 🔒 below) are encrypted before they are stored. The UI and API never return them: they show only whether a value is set and its last four characters. To change one, type a new value. To remove it, tick *Remove the saved value*.

## Settings reference

### General

| Setting | Default | Env | Notes |
|---|---|---|---|
| Your name | Tech Explorer | `DISPLAY_NAME` | Used in the digest greeting. |
| Public URL of this app | (empty) | `PUBLIC_BASE_URL`, `API_BASE_URL` | Base for digest click and feedback links, for example `https://pulse.example.com`. When empty, digests link straight to articles and have no feedback buttons. |

### AI provider (primary) and AI provider (fallback)

Two OpenAI-compatible providers. A request that fails on the primary is retried there (up to 3 attempts for rate limits, timeouts, server errors and malformed replies), then sent to the fallback. A provider is used only when it is enabled and has both a base URL and a key.

| Setting | Primary default | Fallback default | Env (primary / fallback) |
|---|---|---|---|
| Use this provider | on | on | |
| API base URL | `https://integrate.api.nvidia.com/v1` | `https://api.groq.com/openai/v1` | |
| API key 🔒 | | | `NVIDIA_API_KEY` / `GROQ_API_KEY` |
| Digest model | `nvidia/nemotron-3.5-super-vl-120b-a12b` | `openai/gpt-oss-20b` | `NVIDIA_MODEL` / `GROQ_MODEL` |
| Analysis model | `nvidia/nemotron-3.5-super-vl-120b-a12b` | `openai/gpt-oss-120b` | `NVIDIA_MODEL` / `GROQ_RESEARCH_MODEL` |
| Fact-check model | `nvidia/nemotron-3.5-bolt-e4b` | `openai/gpt-oss-20b` | `NVIDIA_FAST_MODEL` / `GROQ_FAST_MODEL` |

Any OpenAI-compatible endpoint works: OpenAI (`https://api.openai.com/v1`), OpenRouter, or a local Ollama (`http://host.docker.internal:11434/v1` with any placeholder key). *Test connection* sends one short request to each model, using the values in the form, before you save.

### Delivery

| Setting | Default | Env |
|---|---|---|
| Slack incoming webhook 🔒 | | `SLACK_WEBHOOK_URL` |
| Discord webhook 🔒 | | `DISCORD_WEBHOOK_URL` |
| Articles per digest (1 to 40) | 12 | `TOP_N_ARTICLES` |
| Max articles per source (1 to 40) | 3 | |

*Test connection* posts a short test message to each configured channel.

### Pipeline

| Setting | Default | Env | Notes |
|---|---|---|---|
| Ignore articles older than (days) | 14 | `COLLECTION_INTERVAL_DAYS` | |
| Newest items read per feed | 15 | | |
| Articles analysed per pipeline run | 50 | | Each can cost up to two AI calls. |
| Parallel AI calls | 3 | `MAX_CONCURRENCY` | Raise only if your provider's rate limit allows. |
| Minimum article text (characters) | 200 | | Shorter feed entries are read from the article page (public addresses only, 2 MB, 10 s). If that fails, the article is scored from its title, and the summary says so. |
| Delivery threshold (0 to 10) | 3.5 | `DELIVERY_THRESHOLD` | Final score below this means rejected. Check the rejected articles before changing it. |
| Breaking-news threshold (0 to 10) | 8.0 | `BREAKING_THRESHOLD` | |
| Duplicate similarity (0.5 to 1) | 0.92 | `NEAR_DUPLICATE_THRESHOLD` | |

### Research

| Setting | Default | Env |
|---|---|---|
| Fact-check summaries | on | |
| Add web search context | off | `ENABLE_WEB_SEARCH` |
| Tavily API key 🔒 | | `TAVILY_API_KEY` |

### Schedule

Cron expressions (`minute hour day month weekday`) in the chosen time zone. The form rejects invalid expressions. Changes apply within a few seconds, without a restart.

| Job | Default | Env |
|---|---|---|
| Time zone | UTC | `TECHPULSE_TIMEZONE` |
| Collect feeds | `0 */3 * * *` (every 3 hours) | |
| Run pipeline | `0 */6 * * *` (every 6 hours) | |
| Export to Hugging Face | `0 0 * * 0` (Sundays 00:00) | |
| Delete old data | `0 1 * * 0` (Sundays 01:00) | |

Each job can be switched off. The analyse and send-digest steps can also be started on their own from the dashboard.

### Retention

| Setting | Default |
|---|---|
| Keep data for (days) | 90 |

Applies to articles (and their feedback), job runs and AI call logs.

### Monitoring

| Setting | Default | Env |
|---|---|---|
| Healthchecks ping key 🔒 | | `HC_PING_KEY` |
| Healthchecks ping URL | `https://hc-ping.com` | `HC_PING_URL` |

After each scheduled run, the worker pings `<url>/<key>/<slug>/<exit status>` (0 for success, 1 for failure) for the checks `techpulse-collect`, `techpulse-pipeline`, `techpulse-hf-export` and `techpulse-purge`. These are the same slugs version 1 used, so existing checks keep working. Create them in Healthchecks with a schedule matching yours. Manual runs and skipped runs do not ping. *Test connection* checks only that the ping service is reachable; it does not ping a check.

### Export

| Setting | Default | Env |
|---|---|---|
| Hugging Face token 🔒 | | `HF_TOKEN` |
| Dataset repository | | `HF_REPO_ID` |
| Private dataset | on | |

The export job writes every analysed article to `data/archive.parquet` in the dataset. It is skipped, and the dashboard says so, until both token and repository are set. The token is also used to download the embedding model.

### Interests (Interests page)

| Setting | Effect |
|---|---|
| Tracked topics | Given to the AI, which scores relevance to them; also matched against the topics it extracts. |
| Blocked keywords | An article with any of these in its title or text is rejected before any AI call, unless it also matches a tracked or priority topic. |
| Priority topics | Matching articles get a score boost. |

Topics and keywords match whole words or phrases, with an optional plural: `LLM` matches "LLMs", and `AI` no longer matches "said".

From the command line: `pulse topics show` and `pulse topics set --tracked "Python,Rust" --blocked crypto --priority CVE`.

## API

Everything the UI does goes through the JSON API under `/api`, so it can be scripted with `API_TOKEN`:

```bash
curl -H "Authorization: Bearer $API_TOKEN" https://pulse.example.com/api/status
curl -X POST -H "Authorization: Bearer $API_TOKEN" -H "Content-Type: application/json" -d '{}' \
     https://pulse.example.com/api/jobs/pipeline/run
```

| Endpoint | Purpose |
|---|---|
| `GET /api/status` | Health, counts, configuration problems, jobs |
| `GET /api/settings`, `PUT /api/settings/{group}`, `POST /api/settings/{group}/test` | Read, save and test settings (`{"values": {...}}`; `null` resets a value) |
| `GET/POST /api/feeds`, `PATCH/DELETE /api/feeds/{id}`, `POST /api/feeds/test`, `POST /api/feeds/import` | Manage feeds |
| `GET /api/jobs`, `POST /api/jobs/{job}/run`, `GET /api/runs`, `GET /api/runs/{id}` | Jobs and history |
| `GET /api/articles`, `POST /api/articles/{id}/feedback`, `POST /api/articles/{id}/requeue` | Articles |
| `POST /api/ask` | Question answering over your archive |
| `GET /health` | Unauthenticated liveness and database check |

With `DEBUG=true`, the full OpenAPI description is at `/api/docs`.
