import pytest
from fastapi.testclient import TestClient

from techpulse import db, security
from techpulse.web.app import create_app

pytestmark = pytest.mark.usefixtures("clean_db")
PASSWORD = "correct horse battery staple"
JSON = {"content-type": "application/json"}


@pytest.fixture
def anon():
    return TestClient(create_app(run_lifespan=False), base_url="https://testserver")


@pytest.fixture
def client(anon):
    r = anon.post("/api/auth/login", json={"password": PASSWORD})
    assert r.status_code == 200
    return anon


def article(status="ready", title="Hello", url="https://example.com/a"):
    return db.fetch_one(
        "INSERT INTO techpulse.articles (url, url_key, title, title_key, status, score, summary, content) "
        "VALUES (%s, %s, %s, %s, %s, 5, 'S', 'body') RETURNING id::text AS id",
        (url, url, title, title.lower(), status))["id"]


# ── Auth ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("method,path", [
    ("get", "/api/status"), ("get", "/api/settings"), ("put", "/api/settings/general"), ("get", "/api/feeds"),
    ("post", "/api/feeds"), ("delete", "/api/feeds/1"), ("post", "/api/jobs/pipeline/run"), ("get", "/api/runs"),
    ("get", "/api/articles"), ("post", "/api/ask"), ("post", "/api/settings/delivery/test"),
])
def test_api_requires_sign_in(anon, method, path):
    r = getattr(anon, method)(path) if method in ("get", "delete") else getattr(anon, method)(path, json={})
    assert r.status_code == 401


def test_login_logout_and_rate_limit(anon):
    assert anon.get("/api/auth/state").json()["authenticated"] is False
    assert anon.post("/api/auth/login", json={"password": "nope"}).status_code == 401
    r = anon.post("/api/auth/login", json={"password": PASSWORD})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "secure" in cookie
    assert anon.get("/api/auth/state").json()["authenticated"] is True
    anon.post("/api/auth/logout", headers=JSON, json={})
    assert anon.get("/api/status").status_code == 401
    for _ in range(9):
        anon.post("/api/auth/login", json={"password": "nope"})
    assert anon.post("/api/auth/login", json={"password": PASSWORD}).status_code == 429


def test_api_token(anon):
    assert anon.get("/api/feeds", headers={"Authorization": "Bearer test-api-token"}).status_code == 200
    assert anon.get("/api/feeds", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_cross_origin_writes_are_refused(client):
    r = client.post("/api/jobs/collect/run", json={}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/api/jobs/collect/run", content="x", headers={"content-type": "text/plain"})
    assert r.status_code == 415
    assert client.post("/api/jobs/collect/run", json={}, headers={"Origin": "https://testserver"}).status_code == 202


# ── Status and settings ───────────────────────────────────────────────────────

def test_status_reports_issues_and_jobs(client):
    body = client.get("/api/status").json()
    assert body["database"]["ok"] and body["worker"]["ok"] is False
    areas = {i["area"] for i in body["issues"]}
    assert {"worker", "feeds", "ai"} <= areas
    assert {j["name"] for j in body["jobs"]} == {"pipeline", "collect", "enrich", "deliver", "export", "purge"}


def test_settings_validation_errors_are_per_field(client):
    r = client.put("/api/settings/pipeline", json={"values": {"batch_size": 0, "delivery_threshold": "x"}})
    assert r.status_code == 422 and set(r.json()["errors"]) == {"batch_size", "delivery_threshold"}
    assert client.put("/api/settings/nope", json={"values": {}}).status_code == 404


def test_secrets_are_write_only(client):
    hook = "https://webhooks.example/discord/1/topsecretvalue"
    r = client.put("/api/settings/delivery", json={"values": {"discord_webhook_url": hook, "digest_size": 8}})
    assert r.status_code == 200
    assert "topsecretvalue" not in r.text and "topsecretvalue" not in client.get("/api/settings").text
    field = {f["key"]: f for f in r.json()["group"]["fields"]}
    assert field["discord_webhook_url"]["is_set"] and field["discord_webhook_url"]["source"] == "saved"
    assert field["digest_size"]["value"] == 8
    # Saving other fields keeps the secret; null resets a field to its default.
    client.put("/api/settings/delivery", json={"values": {"digest_size": None}})
    from techpulse import settings
    cfg = settings.load()
    assert cfg.delivery.discord_webhook_url == hook and cfg.delivery.digest_size == 12
    stored = db.fetch_one("SELECT value FROM techpulse.settings WHERE key = 'delivery'")["value"]
    assert "topsecretvalue" not in str(stored)


def test_settings_test_endpoint_uses_unsaved_values(client, monkeypatch):
    from techpulse import integrations
    seen = {}
    monkeypatch.setattr(integrations, "test_delivery",
                        lambda values: seen.update(vars(values)) or {"ok": True, "message": "sent", "details": []})
    r = client.post("/api/settings/delivery/test",
                    json={"values": {"slack_webhook_url": "https://hooks.slack.com/services/x"}})
    assert r.json()["ok"] and seen["slack_webhook_url"] == "https://hooks.slack.com/services/x"
    assert client.post("/api/settings/general/test", json={"values": {}}).status_code == 404


# ── Feeds ─────────────────────────────────────────────────────────────────────

def test_feed_crud(client, monkeypatch):
    from techpulse import integrations
    monkeypatch.setattr(integrations, "test_feed", lambda url: {"ok": False, "message": "No entries", "details": []})
    r = client.post("/api/feeds", json={"url": "https://blog.example/feed"})
    assert r.status_code == 422 and r.json()["detail"] == "No entries"
    r = client.post("/api/feeds", json={"url": "https://www.blog.example/feed", "validate": False})
    assert r.status_code == 201 and r.json()["feed"]["name"] == "blog.example"
    fid = r.json()["feed"]["id"]
    assert client.post("/api/feeds", json={"url": "https://www.blog.example/feed", "validate": False}).status_code == 409
    assert client.patch(f"/api/feeds/{fid}", json={"is_active": False, "name": "Blog"}).json()["feed"]["is_active"] is False
    assert client.patch(f"/api/feeds/{fid}", json={"name": "  "}).status_code == 422
    feeds = client.get("/api/feeds").json()["feeds"]
    assert feeds[0]["name"] == "Blog" and feeds[0]["quality"] == 0.5
    assert client.delete(f"/api/feeds/{fid}").json()["deleted"]
    assert client.delete(f"/api/feeds/{fid}").status_code == 404
    assert client.post("/api/feeds", json={"url": "notaurl", "validate": False}).status_code == 422


def test_feed_import(client):
    text = "# comment\nhttps://a.example/rss\nB Feed | https://b.example/rss\nnot a url\nhttps://a.example/rss\n"
    assert client.post("/api/feeds/import", json={"text": text}).json() == {
        "added": 2, "existing": 1, "invalid": ["not a url"]}


# ── Jobs and articles ─────────────────────────────────────────────────────────

def test_run_job_queues_once(client):
    first = client.post("/api/jobs/pipeline/run", json={}).json()
    second = client.post("/api/jobs/pipeline/run", json={}).json()
    assert first["created"] and not second["created"] and first["run_id"] == second["run_id"]
    assert client.post("/api/jobs/nope/run", json={}).status_code == 404
    runs = client.get("/api/runs").json()["runs"]
    assert runs[0]["status"] == "queued" and runs[0]["job"] == "pipeline"


def test_articles_filter_feedback_and_requeue(client):
    a = article("ready", "Ready one")
    b = article("rejected", "Rejected one", "https://example.com/b")
    body = client.get("/api/articles", params={"status": "rejected"}).json()
    assert body["total"] == 1 and body["articles"][0]["id"] == b
    assert client.get("/api/articles", params={"q": "ready"}).json()["total"] == 1
    assert client.post(f"/api/articles/{a}/feedback", json={"signal": "saved"}).status_code == 200
    assert client.post(f"/api/articles/{a}/feedback", json={"signal": "bogus"}).status_code == 422
    assert client.get("/api/articles", params={"q": "ready"}).json()["articles"][0]["signals"] == ["saved"]
    assert client.post(f"/api/articles/{b}/requeue", json={}).status_code == 200
    assert client.post(f"/api/articles/{a}/requeue", json={}).status_code == 409
    assert client.post("/api/articles/not-a-uuid/feedback", json={"signal": "saved"}).status_code == 404


def test_ask_needs_ai_provider(client):
    assert client.post("/api/ask", json={"question": "what is new in rust?"}).status_code == 409


# ── Public endpoints ──────────────────────────────────────────────────────────

def test_health_and_headers(anon):
    r = anon.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "healthy"
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    index = anon.get("/")
    assert index.status_code == 200 and "<script" in index.text and "app.js" in index.text
    assert anon.get("/static/app.js").status_code == 200
    assert anon.get("/api/docs").status_code == 404


def test_click_link_records_and_redirects(anon):
    a = article(url="https://example.com/story?x=1")
    url = "https://example.com/story?x=1"
    token = security.sign(security.click_message(a, url))
    r = anon.get(f"/articles/{a}/click", params={"redirect": url, "token": token}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == url
    assert db.fetch_one("SELECT signal FROM techpulse.feedback")["signal"] == "clicked"
    bad = anon.get(f"/articles/{a}/click", params={"redirect": "https://evil.example", "token": token},
                   follow_redirects=False)
    assert bad.status_code == 403


def test_legacy_click_and_action_links_still_work(anon):
    a = article()
    url = "https://example.com/a"
    token = security.sign(f"click:{a}:user-9:{url}")
    r = anon.get(f"/articles/{a}/click", params={"user_id": "user-9", "redirect": url, "token": token},
                 follow_redirects=False)
    assert r.status_code == 302
    token = security.sign(f"action:{a}:user-9:more_like_this")
    r = anon.get(f"/articles/{a}/action", params={"user_id": "user-9", "signal": "more_like_this", "token": token})
    assert r.status_code == 200 and "Liked" in r.text


def test_internal_redirects_are_refused(anon):
    a = article()
    for target in ("http://localhost:8089/api", "http://169.254.169.254/latest", "javascript:alert(1)"):
        token = security.sign(security.click_message(a, target))
        r = anon.get(f"/articles/{a}/click", params={"redirect": target, "token": token}, follow_redirects=False)
        assert r.status_code == 400


def test_action_links_validate_signal_and_token(anon):
    a = article()
    good = security.sign(security.action_message(a, "saved"))
    assert anon.get(f"/articles/{a}/action", params={"signal": "saved", "token": good}).status_code == 200
    assert anon.get(f"/articles/{a}/action", params={"signal": "saved", "token": "x"}).status_code == 403
    evil = security.sign(security.action_message(a, "drop"))
    assert anon.get(f"/articles/{a}/action", params={"signal": "drop", "token": evil}).status_code == 400
    assert db.fetch_one("SELECT count(*) AS n FROM techpulse.feedback")["n"] == 1


@pytest.mark.parametrize("headers, secure", [
    ({}, False),
    ({"X-Forwarded-Proto": "https"}, True),
    ({"CF-Visitor": '{"scheme":"https"}'}, True),
    ({"CF-Visitor": '{"scheme":"http"}'}, False),
])
def test_session_cookie_secure_behind_proxies(headers, secure):
    plain = TestClient(create_app(run_lifespan=False), base_url="http://testserver")
    r = plain.post("/api/auth/login", json={"password": PASSWORD}, headers=headers)
    assert r.status_code == 200
    assert ("secure" in r.headers["set-cookie"].lower()) is secure
