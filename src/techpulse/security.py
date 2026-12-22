"""Secret encryption, digest-link signing, and admin sessions."""

import base64
import hashlib
import hmac
import time

from cryptography.fernet import Fernet, InvalidToken

from techpulse.config import get_bootstrap

SESSION_TTL_SECONDS = 7 * 24 * 3600


class SecretKeyMissing(RuntimeError):
    pass


def _derive(purpose: str) -> bytes:
    key = get_bootstrap().effective_secret_key
    if not key:
        raise SecretKeyMissing("SECRET_KEY is not set")
    return hmac.new(key.encode("utf-8"), f"techpulse:{purpose}".encode(), hashlib.sha256).digest()


def _fernet() -> Fernet:
    return Fernet(base64.urlsafe_b64encode(_derive("settings-encryption")))


def encrypt(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken as e:
        raise ValueError("Stored secret cannot be decrypted; was SECRET_KEY changed?") from e


# ── Digest links ──────────────────────────────────────────────────────────────


def _link_key() -> bytes:
    key = get_bootstrap().link_signing_key
    if not key:
        raise SecretKeyMissing("SECRET_KEY is not set")
    return key.encode("utf-8")


def sign(message: str) -> str:
    return hmac.new(_link_key(), message.encode("utf-8"), hashlib.sha256).hexdigest()


def verify(message: str, token: str) -> bool:
    try:
        expected = sign(message)
    except SecretKeyMissing:
        return False
    return hmac.compare_digest(expected, token or "")


def click_message(article_id: str, url: str, user_id: str | None = None) -> str:
    # Links from the multi-user version include the user id in the signed message.
    if user_id:
        return f"click:{article_id}:{user_id}:{url}"
    return f"click:{article_id}:{url}"


def action_message(article_id: str, signal: str, user_id: str | None = None) -> str:
    if user_id:
        return f"action:{article_id}:{user_id}:{signal}"
    return f"action:{article_id}:{signal}"


# ── Admin sessions ────────────────────────────────────────────────────────────


def check_password(candidate: str) -> bool:
    expected = get_bootstrap().admin_password
    if not expected or not candidate:
        return False
    return hmac.compare_digest(
        hashlib.sha256(candidate.encode("utf-8")).digest(),
        hashlib.sha256(expected.encode("utf-8")).digest(),
    )


def check_api_token(candidate: str) -> bool:
    expected = get_bootstrap().api_token
    if not expected or not candidate:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def _password_fingerprint() -> str:
    # Changing ADMIN_PASSWORD invalidates every existing session.
    return hashlib.sha256(get_bootstrap().admin_password.encode("utf-8")).hexdigest()[:16]


def _session_mac(payload: str) -> str:
    return hmac.new(_derive("session"), payload.encode("ascii"), hashlib.sha256).hexdigest()


def issue_session(now: float | None = None) -> str:
    expires = int((now or time.time()) + SESSION_TTL_SECONDS)
    payload = f"{expires}.{_password_fingerprint()}"
    return f"{payload}.{_session_mac(payload)}"


def valid_session(token: str | None, now: float | None = None) -> bool:
    if not token or not get_bootstrap().admin_password:
        return False
    try:
        expires, fingerprint, mac = token.split(".")
        payload = f"{expires}.{fingerprint}"
        if not hmac.compare_digest(mac, _session_mac(payload)):
            return False
        if not hmac.compare_digest(fingerprint, _password_fingerprint()):
            return False
        return int(expires) > (now or time.time())
    except (ValueError, SecretKeyMissing):
        return False


def mask(secret: str) -> str:
    if not secret:
        return ""
    return f"ends in {secret[-4:]}" if len(secret) >= 12 else "set"
