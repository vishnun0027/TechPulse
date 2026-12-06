from typing import Optional

from fastapi import Header, HTTPException, status
from loguru import logger
from supabase_auth.errors import AuthApiError

from shared.db import supabase

# Supabase Auth statuses that mean "this token is not valid"
_REJECTED_TOKEN_STATUSES = {400, 401, 403, 404}


def get_current_user_id(authorization: Optional[str] = Header(None)) -> str:
    """
    Returns the user_id of the Supabase access token in the 'Authorization' header.

    Supabase Auth verifies the token, so signing key rotation, expiry and deleted
    users are handled there. There is deliberately no fallback for tests or
    development: a caller-supplied user id must never be trusted.
    """
    scheme, _, token = (authorization or "").partition(" ")
    token = token.strip()
    # An empty token must stop here: get_user("") would use the client's own session.
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authorization Bearer token is required.",
        )

    try:
        response = supabase.auth.get_user(token)
    except AuthApiError as e:
        if e.status in _REJECTED_TOKEN_STATUSES:
            logger.warning(f"Rejected access token: {e.code or e.status}")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired authentication token.",
            ) from e
        logger.error(f"Supabase Auth error while verifying token: {e.status}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service unavailable.",
        ) from e
    except Exception as e:
        logger.error(f"Could not verify token with Supabase Auth: {type(e).__name__}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service unavailable.",
        ) from e

    if not response or not response.user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired authentication token.",
        )
    return str(response.user.id)
