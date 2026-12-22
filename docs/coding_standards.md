# TechPulse Coding Standards

**Author:** Vishnu
**Last Updated:** 2026-12-22

This document outlines the strict coding standards and conventions enforced across the TechPulse codebase.

## 1. Code Formatting & Linting
We use **Ruff** as our primary linter and formatter to enforce standard Python PEP8 styles and maximize execution speed.
- **Line Length:** 120 characters maximum (handled automatically by Ruff).
- **Indentation:** 4 spaces (no tabs).
- **Automation:** Always run `uvx ruff check --fix .` and `uvx ruff format .` before pushing code to ensure compliance.

## 2. Professional Output (No Emojis)
To maintain a clean, ASCII-only codebase:
- **No Emojis:** Do not use emojis in Python source code strings, docstrings, system prompts, CLI outputs, or loggers.
- Keep payloads, digests, and terminal logs highly professional. 
- *Exceptions:* Emojis are only permitted in front-end configurations if specifically injected outside of the backend processing logic.

## 3. Concurrency
The pipeline is synchronous code run by one worker process; parallelism is explicit and bounded.
- **Threads, not an event loop:** feed fetching and AI calls run in `ThreadPoolExecutor`s sized by settings (`max_concurrency`) or small constants. FastAPI endpoints are plain `def` functions, which Starlette runs in its thread pool.
- **One job at a time:** jobs take the Postgres advisory lock in `db.job_lock()`. Do not add a second scheduler or background thread that writes pipeline state.
- **Cancellation:** long loops check `ctx.stop` so SIGTERM can stop a job between items.

## 4. Type Hinting
- Annotate function arguments and return types with built-in generics (`list[str]`, `dict[str, Any]`, `X | None`).
- Use Pydantic models for request bodies and bootstrap configuration. Runtime settings are declared once in `settings/schema.py`; do not read settings from the environment anywhere else.

## 5. Testing
- Write tests with `pytest`. Unit tests (`tests/unit/`) need nothing external. Integration tests (`tests/integration/`) need a disposable Postgres with pgvector in `TEST_DATABASE_URL`, and are skipped without it.
- Tests never call real AI providers, webhooks or feeds. Use the `FakeLLM` and `fake_embed` fixtures from `tests/conftest.py`, the `deliver.new_client()` seam, or `monkeypatch`.
- Tests never read the project's `.env`: `conftest.py` points `TECHPULSE_ENV_FILE` at a file that does not exist.

## 6. Error Handling & Retries
- External HTTP calls have explicit timeouts. Retries live in one place per integration: `llm.py` for AI calls, with backoff, Retry-After and provider fallback, and `pipeline/deliver.py` for webhooks.
- A stage that cannot do its work raises `StageError` with a message a person can act on. The job records it, and the UI shows it.
- Never use a bare `except:`. Catch specific exceptions, or `except Exception as e:` with a `# noqa: BLE001` comment that says why.
- Never log secrets or webhook URLs; log the exception type instead of a message that may contain the URL.

## 7. Lazy Loading
- Heavy resources (the embedding model, the database pool, HTTP clients) are created on first use, so `pulse --help`, the CLI and the app start quickly.

## 8. Database Changes
- Schema changes are new numbered files in `migrations/` (`002_...sql`). Never edit a migration that has been released.
- Use parameterised queries (`%s`) only; never format values into SQL.
