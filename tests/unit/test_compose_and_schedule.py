from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

from techpulse import jobs
from techpulse.pipeline import compose


def test_assign_theme():
    assert compose.assign_theme({"title": "New LLM beats GPT", "summary": ""}) == "Generative AI"
    assert compose.assign_theme({"title": "Critical CVE patched", "summary": ""}) == "Security"
    assert compose.assign_theme({"title": "Gardening tips", "summary": ""}) == "Quiet Signals"


def test_group_by_theme_keeps_order_and_drops_empty_sections():
    groups = compose.group_by_theme([{"title": "CVE one"}, {"title": "Gardening"}, {"title": "CVE two"}])
    assert list(groups) == ["Security", "Quiet Signals"]
    assert [a["title"] for a in groups["Security"]] == ["CVE one", "CVE two"]


def test_seniority_boost_lifts_older_articles():
    now = datetime(2026, 12, 22, tzinfo=timezone.utc)
    rows = [{"id": "new", "score": 6.0, "processed_at": now},
            {"id": "old", "score": 4.0, "processed_at": now - timedelta(days=3)}]
    assert [a["id"] for a in compose.with_seniority_boost(rows, now)] == ["old", "new"]


def test_intro_failure_returns_none(fake_llm):
    assert compose.write_intro(fake_llm(intro=None), [{"title": "x"}]) is None
    assert compose.write_intro(fake_llm(intro="Hello."), [{"title": "x"}]) == "Hello."


def schedule(**kw):
    base = dict(timezone="UTC", collect_enabled=True, collect_cron="0 */3 * * *", pipeline_enabled=True,
                pipeline_cron="0 */6 * * *", export_enabled=False, export_cron="0 0 * * 0", purge_enabled=True,
                purge_cron="0 1 * * 0")
    base.update(kw)
    return NS(schedule=NS(**base), export=NS(hf_token="", hf_repo_id=""),
              llm_primary=NS(enabled=True, base_url="u", api_key="k"),
              llm_fallback=NS(enabled=False, base_url="", api_key=""))


def test_next_time_respects_time_zone():
    after = datetime(2026, 12, 22, 10, 30, tzinfo=timezone.utc)
    assert jobs.next_time("0 12 * * *", "UTC", after) == datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
    # 12:00 in Kolkata is 06:30 UTC, already past, so the next one is tomorrow.
    assert jobs.next_time("0 12 * * *", "Asia/Kolkata", after) == datetime(2026, 12, 23, 6, 30, tzinfo=timezone.utc)


def test_scheduler_plans_first_then_fires_once():
    s = jobs.Scheduler()
    cfg = schedule()
    t0 = datetime(2026, 12, 22, 10, 30, tzinfo=timezone.utc)
    assert s.due(cfg, t0) is None  # first sight only plans
    assert s.due(cfg, t0 + timedelta(minutes=10)) is None
    t1 = datetime(2026, 12, 22, 12, 0, 1, tzinfo=timezone.utc)
    assert s.due(cfg, t1) == "pipeline"
    s.done("pipeline", cfg, t1)
    assert s.due(cfg, t1) == "collect"
    s.done("collect", cfg, t1)
    assert s.due(cfg, t1) is None


def test_schedule_edit_replans():
    s = jobs.Scheduler()
    t0 = datetime(2026, 12, 22, 10, 30, tzinfo=timezone.utc)
    s.due(schedule(), t0)
    edited = schedule(collect_cron="45 10 * * *", pipeline_enabled=False)
    assert s.due(edited, t0) is None
    assert s.due(edited, datetime(2026, 12, 22, 10, 45, 1, tzinfo=timezone.utc)) == "collect"


def test_upcoming_hides_disabled_and_unready_jobs():
    up = jobs.upcoming(schedule(export_enabled=True), datetime(2026, 12, 22, 10, 30, tzinfo=timezone.utc))
    assert up["export"] is None  # no token or repository
    assert up["pipeline"] == datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)


def test_cap_per_source_keeps_best_of_each_source_in_order():
    ranked = [{"id": i, "source": src} for i, src in enumerate(["dev.to", "Dev.to", "HN", "dev.to", "dev.to", "HN"])]
    assert [a["id"] for a in compose.cap_per_source(ranked, 2)] == [0, 1, 2, 5]
    assert compose.cap_per_source(ranked, 40) == ranked
