# TechPulse

[![CI/CD Pipeline](https://github.com/vishnun0027/TechPulse/actions/workflows/ci-cd.yml/badge.svg)](https://github.com/vishnun0027/TechPulse/actions/workflows/ci-cd.yml)

*A personal, self-hosted tech news pipeline.*

TechPulse reads your RSS and Atom feeds, drops duplicates and stale stories, scores what is left against your interests with local embeddings and an LLM, writes a short summary with a "why it matters" line, and sends a themed digest to Slack or Discord. Like, Dislike and Save links in the digest teach the ranking what you prefer.

It is built for one person on one small server, and is configured from a web UI.

## How it works

```
feeds ──> collect ──> analyse ──> digest ──> Slack / Discord
            │            │           │
            └────── Postgres + pgvector ──────┘
```

1. **Collect** fetches each feed (with conditional requests), skips known URLs and titles, and drops blocked keywords.
2. **Analyse** embeds each article, rejects near-duplicates, measures novelty, source quality and similarity to articles you liked, then asks the LLM for a summary and a relevance score, and optionally fact-checks the summary.
3. **Digest** picks the best articles, groups them by theme, writes a two-sentence introduction and delivers it. Only articles a channel accepted are marked delivered.

Every decision is stored, so the UI shows why an article was rejected.

## Quick start

Requirements: Docker with Compose, and an API key for any OpenAI-compatible LLM (Groq, NVIDIA, OpenAI, OpenRouter, or a local Ollama).

```bash
git clone https://github.com/vishnun0027/TechPulse.git && cd TechPulse
cp .env.example .env
# set ADMIN_PASSWORD in .env (deploy.sh generates the database password and secret key)
./scripts/deploy.sh
```

Open http://127.0.0.1:8089, sign in, then:

1. **Settings → AI provider**: paste an API key and press *Test connection*.
2. **Feeds**: add a few feeds.
3. **Interests**: list the topics you care about.
4. **Settings → Delivery**: add a Slack or Discord webhook and send a test message.
5. **Dashboard → Run pipeline now**.

To reach the UI from elsewhere, put Cloudflare Tunnel or a reverse proxy with HTTPS in front of port 8089, and set **Settings → General → Public URL** so digest links can record feedback.

## Documentation

- [Architecture](docs/architecture.md): components, data model, pipeline and design decisions.
- [Configuration](docs/configuration.md): every setting, environment variables, and how values are resolved.
- [Operations](docs/operations.md): deployment, upgrading from 1.x, backups, monitoring and troubleshooting.
- [Execution plan](EXECUTION_PLAN.md): the architecture review behind version 2.

## License

Released under the [MIT License](LICENSE).
