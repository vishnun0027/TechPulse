import pytest

from techpulse import security
from techpulse.config import reset_bootstrap_cache


def test_encrypt_round_trip():
    token = security.encrypt("s3cret")
    assert token != "s3cret"
    assert security.decrypt(token) == "s3cret"


def test_decrypt_with_another_key_fails(monkeypatch):
    token = security.encrypt("s3cret")
    monkeypatch.setenv("SECRET_KEY", "another-key")
    reset_bootstrap_cache()
    try:
        with pytest.raises(ValueError):
            security.decrypt(token)
    finally:
        monkeypatch.setenv("SECRET_KEY", "test-secret-key")
        reset_bootstrap_cache()


def test_link_signatures():
    token = security.sign(security.click_message("a1", "https://example.com/x"))
    assert security.verify(security.click_message("a1", "https://example.com/x"), token)
    assert not security.verify(security.click_message("a1", "https://evil.example/x"), token)
    assert not security.verify(security.click_message("a2", "https://example.com/x"), token)


def test_links_from_the_multi_user_version_still_verify():
    legacy = security.sign("click:a1:user-9:https://example.com/x")
    assert security.verify(security.click_message("a1", "https://example.com/x", "user-9"), legacy)
    action = security.sign("action:a1:user-9:saved")
    assert security.verify(security.action_message("a1", "saved", "user-9"), action)


def test_sessions(monkeypatch):
    token = security.issue_session(now=1000.0)
    assert security.valid_session(token, now=1001.0)
    assert not security.valid_session(token, now=1000.0 + security.SESSION_TTL_SECONDS + 1)
    assert not security.valid_session(token[:-1] + ("0" if token[-1] != "0" else "1"), now=1001.0)
    assert not security.valid_session(None)
    assert not security.valid_session("garbage")
    monkeypatch.setenv("ADMIN_PASSWORD", "changed")
    reset_bootstrap_cache()
    try:
        assert not security.valid_session(token, now=1001.0)
    finally:
        monkeypatch.setenv("ADMIN_PASSWORD", "correct horse battery staple")
        reset_bootstrap_cache()


def test_password_and_token_checks():
    assert security.check_password("correct horse battery staple")
    assert not security.check_password("wrong")
    assert not security.check_password("")
    assert security.check_api_token("test-api-token")
    assert not security.check_api_token("test-api-token2")


def test_mask():
    assert security.mask("") == ""
    assert security.mask("short") == "set"
    assert security.mask("abcdefghijklmnop") == "ends in mnop"
