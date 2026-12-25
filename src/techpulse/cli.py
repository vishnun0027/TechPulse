"""pulse: command line for running and inspecting TechPulse."""

import sys
from pathlib import Path
from urllib.parse import urlparse

import typer
from rich.console import Console
from rich.table import Table

from techpulse import __version__, db

# Tracebacks never show local variables: they can hold connection strings and keys, and deploy
# output ends up in CI logs.
app = typer.Typer(name="pulse", help="TechPulse: your personal tech news pipeline.", no_args_is_help=True,
                  pretty_exceptions_show_locals=False)
feeds_app = typer.Typer(help="Manage feeds.", no_args_is_help=True)
topics_app = typer.Typer(help="Manage interests.", no_args_is_help=True)
app.add_typer(feeds_app, name="feeds")
app.add_typer(topics_app, name="topics")
console = Console()


def _ready() -> None:
    from techpulse.logging import setup_logging

    setup_logging()
    try:
        db.migrate()
    except db.DatabaseNotConfigured:
        console.print("[red]DATABASE_URL is not set.[/red]")
        raise typer.Exit(1)


def _version(value: bool) -> None:
    if value:
        console.print(f"TechPulse {__version__}")
        raise typer.Exit()


@app.callback()
def main(version: bool = typer.Option(False, "--version", callback=_version, is_eager=True)) -> None:
    """Run `pulse serve` for the web UI and `pulse worker` for scheduled jobs."""


# ── Processes ─────────────────────────────────────────────────────────────────


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8089, reload: bool = False) -> None:
    """Start the web app and API."""
    import uvicorn

    uvicorn.run("techpulse.web.app:app", host=host, port=port, reload=reload, proxy_headers=True,
                forwarded_allow_ips="127.0.0.1", log_config=None)


@app.command()
def worker() -> None:
    """Start the scheduler and job runner."""
    from techpulse.jobs import Worker

    _ready()
    db.migrate()  # the app does the same on start; the advisory lock makes the two safe together
    w = Worker()
    w.install_signal_handlers()
    w.run_forever()


@app.command("worker-health")
def worker_health(max_age: int = 120) -> None:
    """Exit 0 if the worker wrote a heartbeat recently (container health check)."""
    from techpulse.jobs import heartbeat_age

    age = heartbeat_age()
    if age is None or age > max_age:
        console.print(f"unhealthy (heartbeat age: {age})")
        raise typer.Exit(1)
    console.print(f"healthy ({age:.0f}s)")


@app.command()
def migrate() -> None:
    """Apply database migrations."""
    _ready()
    console.print(f"Schema version: {db.schema_version()}")


@app.command()
def run(job: str = typer.Argument(..., help="pipeline, collect, enrich, deliver, export or purge")) -> None:
    """Run a job now, in this process."""
    from techpulse.jobs import JOBS, JobBusy, execute

    if job not in JOBS:
        console.print(f"[red]Unknown job {job}.[/red] Choose from: {', '.join(JOBS)}")
        raise typer.Exit(2)
    _ready()
    try:
        result = execute(job, "cli", wait_for_lock=False)
    except JobBusy:
        console.print("[yellow]Another job is running. Try again when it has finished.[/yellow]")
        raise typer.Exit(75)
    colour = {"succeeded": "green", "skipped": "yellow"}.get(result["status"], "red")
    console.print(f"[{colour}]{job} {result['status']}[/{colour}]" + (f": {result['error']}" if result["error"] else ""))
    if result["status"] not in ("succeeded", "skipped"):
        raise typer.Exit(1)


@app.command()
def status() -> None:
    """Show article counts, configuration problems and recent runs."""
    from techpulse import settings

    _ready()
    counts = {r["status"]: r["n"] for r in db.fetch_all(
        "SELECT status, count(*) AS n FROM techpulse.articles GROUP BY status")}
    feeds = db.fetch_one("SELECT count(*) FILTER (WHERE is_active) AS active FROM techpulse.feeds")
    table = Table(title="Articles", box=None)
    table.add_column("Status")
    table.add_column("Count", justify="right")
    for s in ("queued", "ready", "delivered", "rejected", "failed"):
        table.add_row(s, str(counts.get(s, 0)))
    console.print(table)
    console.print(f"Active feeds: {feeds['active']}")
    for issue in settings.config_issues(settings.load(), active_feeds=feeds["active"]):
        console.print(f"[{'red' if issue['level'] == 'error' else 'yellow'}]{issue['level']}[/]: {issue['message']}")
    runs = db.fetch_all("SELECT id, job, trigger, status, finished_at, error FROM techpulse.job_runs "
                        "ORDER BY id DESC LIMIT 8")
    if runs:
        rt = Table(title="Recent runs", box=None)
        for col in ("ID", "Job", "Trigger", "Status", "Finished", "Error"):
            rt.add_column(col)
        for r in runs:
            rt.add_row(str(r["id"]), r["job"], r["trigger"], r["status"],
                       r["finished_at"].strftime("%Y-%m-%d %H:%M") if r["finished_at"] else "",
                       (r["error"] or "")[:60])
        console.print(rt)


@app.command()
def digest(limit: int = 10) -> None:
    """Print the articles waiting for the next digest."""
    _ready()
    rows = db.fetch_all("SELECT title, score, source, summary, why_it_matters FROM techpulse.articles "
                        "WHERE status = 'ready' ORDER BY score DESC LIMIT %s", (limit,))
    if not rows:
        console.print("Nothing is waiting for the next digest.")
    for i, r in enumerate(rows, 1):
        console.print(f"\n[bold cyan]{i}. {r['title']}[/bold cyan] [dim]({r['score']:.1f}, {r['source']})[/dim]")
        console.print(r["summary"] or "")
        console.print(f"[dim]Why it matters:[/dim] {r['why_it_matters'] or ''}")


@app.command("import-legacy")
def import_legacy(
    source: str = typer.Option("", "--from", help="Old Supabase database URL (default: LEGACY_DATABASE_URL)"),
    user_id: str = typer.Option("", help="User to import when the old database has several"),
    encryption_key: str = typer.Option("", help="Old ENCRYPTION_KEY for encrypted webhooks (default: env)"),
    once: bool = typer.Option(False, "--once", help="Do nothing if an import has already succeeded (for deploy scripts)"),
) -> None:
    """Copy feeds, interests, webhooks, articles and feedback from TechPulse 1.x."""
    from techpulse import legacy_import
    from techpulse.config import get_bootstrap

    _ready()
    if once and (previous := legacy_import.last_import()):
        console.print(f"Already imported on {previous['at']:%Y-%m-%d}; nothing to do.")
        return
    cfg = get_bootstrap()
    url = source or cfg.legacy_database_url
    if not url:
        console.print("[red]Pass --from or set LEGACY_DATABASE_URL.[/red]")
        raise typer.Exit(2)
    try:
        counts = legacy_import.run(url, user_id or None, encryption_key or cfg.encryption_key)
    except legacy_import.ImportErrorWithHint as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    console.print(f"[green]Imported[/green] {counts['feeds']} feeds, {counts['articles']} articles, "
                  f"{counts['feedback']} feedback signals. Interests and webhooks were copied when present.")


@app.command()
def reset(confirm: bool = typer.Option(False, "--confirm", help="Required")) -> None:
    """Delete all articles, feedback and job history. Feeds and settings are kept."""
    if not confirm:
        console.print("[red]This deletes every article, all feedback and the job history. Pass --confirm.[/red]")
        raise typer.Exit(1)
    _ready()
    with db.conn() as c:
        c.execute("DELETE FROM techpulse.feedback")
        c.execute("DELETE FROM techpulse.articles")
        c.execute("DELETE FROM techpulse.job_runs WHERE status NOT IN ('queued', 'running')")
        c.execute("DELETE FROM techpulse.llm_calls")
        c.execute("UPDATE techpulse.feeds SET etag = NULL, last_modified = NULL")
    console.print("All articles, feedback and history deleted.")


# ── Feeds ─────────────────────────────────────────────────────────────────────


@feeds_app.command("list")
def feeds_list() -> None:
    """Feeds with fetch status, article counts and quality (share of delivered articles you liked)."""
    from techpulse import feeds

    _ready()
    table = Table(box=None)
    for col in ("ID", "Name", "URL", "Active", "Last fetch", "Failures", "Delivered", "Quality"):
        table.add_column(col)
    for r in feeds.overview():
        table.add_row(str(r["id"]), r["name"], r["url"], "yes" if r["is_active"] else "no",
                      r["last_status"] or "-", str(r["consecutive_failures"]), str(r["delivered"]),
                      f"{r['quality']:.2f}")
    console.print(table)


@feeds_app.command("add")
def feeds_add(url: str, name: str = typer.Option("", help="Display name (default: feed title)"),
              no_check: bool = typer.Option(False, "--no-check", help="Skip fetching the feed first")) -> None:
    from techpulse import integrations

    _ready()
    if not no_check:
        result = integrations.test_feed(url)
        if not result["ok"]:
            console.print(f"[red]{result['message']}[/red]")
            raise typer.Exit(1)
        name = name or result.get("title") or ""
    name = (name or urlparse(url).hostname or url).removeprefix("www.")[:200]
    row = db.fetch_one("INSERT INTO techpulse.feeds (name, url) VALUES (%s, %s) ON CONFLICT (url) DO NOTHING "
                       "RETURNING id", (name, url))
    console.print(f"[green]Added[/green] {name}" if row else "[yellow]Already in your feeds.[/yellow]")


@feeds_app.command("remove")
def feeds_remove(feed: str = typer.Argument(..., help="Feed ID or URL")) -> None:
    _ready()
    if feed.isdigit():
        count = db.execute("DELETE FROM techpulse.feeds WHERE id = %s", (int(feed),))
    else:
        count = db.execute("DELETE FROM techpulse.feeds WHERE url = %s", (feed,))
    console.print("Removed." if count else "[yellow]No such feed.[/yellow]")


@feeds_app.command("import")
def feeds_import(file: Path) -> None:
    """Import lines of `URL` or `Name | URL`."""
    from techpulse.web.api import FeedImport, import_feeds

    _ready()
    result = import_feeds(FeedImport(text=file.read_text(encoding="utf-8")))
    console.print(f"Added {result['added']}, already present {result['existing']}, invalid {len(result['invalid'])}")


# ── Topics ────────────────────────────────────────────────────────────────────


@topics_app.command("show")
def topics_show() -> None:
    from techpulse import settings

    _ready()
    interests = settings.load().interests
    for label, values in (("Tracked", interests.allowed), ("Blocked", interests.blocked),
                          ("Priority", interests.priority)):
        console.print(f"[bold]{label}:[/bold] {', '.join(values) or '-'}")


@topics_app.command("set")
def topics_set(
    tracked: str = typer.Option(None, "--tracked", "--allowed", help="Comma-separated"),
    blocked: str = typer.Option(None, "--blocked", help="Comma-separated"),
    priority: str = typer.Option(None, "--priority", help="Comma-separated"),
) -> None:
    """Replace the given lists; lists you leave out stay unchanged."""
    from techpulse import settings

    _ready()
    changes = {k: v.split(",") for k, v in (("allowed", tracked), ("blocked", blocked), ("priority", priority))
               if v is not None}
    if not changes:
        console.print("Pass --tracked, --blocked or --priority.")
        raise typer.Exit(2)
    try:
        settings.save_group("interests", changes)
    except settings.SettingsError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    topics_show()


if __name__ == "__main__":
    sys.exit(app())
