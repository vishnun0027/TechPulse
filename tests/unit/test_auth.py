from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from supabase_auth.errors import AuthApiError, AuthRetryableError

from api.main import app

client = TestClient(app)
USER_ID = "00000000-0000-0000-0000-000000000001"

PROTECTED = [
    ("GET", "/articles/"),
    ("POST", "/articles/1/feedback"),
    ("GET", "/sources/"),
    ("POST", "/sources/"),
    ("PATCH", "/sources/1/toggle"),
    ("GET", "/config/"),
    ("PUT", "/config/"),
    ("GET", "/config/stats"),
    ("POST", "/pipeline/run"),
    ("POST", "/search/rag"),
]


@pytest.fixture
def get_user():
    with patch("api.deps.supabase") as mock_supabase:
        yield mock_supabase.auth.get_user


@pytest.mark.parametrize("method,path", PROTECTED)
def test_user_id_header_alone_is_rejected(get_user, method, path):
    """Regression: X-User-Id used to be trusted when JWT_SECRET was unset."""
    response = client.request(method, path, headers={"X-User-Id": USER_ID})
    assert response.status_code == 401
    get_user.assert_not_called()


@pytest.mark.parametrize("value", ["", "Bearer", "Bearer ", "Bearer    ", "Basic abc"])
def test_malformed_authorization_is_rejected(get_user, value):
    response = client.get("/config/", headers={"Authorization": value})
    assert response.status_code == 401
    get_user.assert_not_called()


@patch("api.routes.config.supabase")
def test_user_comes_from_token_not_header(mock_db, get_user):
    get_user.return_value = SimpleNamespace(user=SimpleNamespace(id=USER_ID))
    by_user = mock_db.table.return_value.select.return_value.eq.return_value.eq
    by_user.return_value.execute.return_value.data = []

    response = client.get(
        "/config/",
        headers={"Authorization": "Bearer good", "X-User-Id": "someone-else"},
    )

    assert response.status_code == 200
    get_user.assert_called_once_with("good")
    by_user.assert_called_once_with("user_id", USER_ID)


@pytest.mark.parametrize(
    "error,expected",
    [
        (AuthApiError("bad jwt", 403, "bad_jwt"), 401),
        (AuthApiError("rate limited", 429, None), 503),
        (AuthRetryableError("down", 503), 503),
        (RuntimeError("network"), 503),
    ],
)
def test_verification_failures_never_grant_access(get_user, error, expected):
    get_user.side_effect = error
    response = client.get("/config/", headers={"Authorization": "Bearer x"})
    assert response.status_code == expected


def test_no_user_returned_is_rejected(get_user):
    get_user.return_value = None
    response = client.get("/config/", headers={"Authorization": "Bearer x"})
    assert response.status_code == 401
