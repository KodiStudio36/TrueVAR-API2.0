"""
Cloudflare Turnstile — the captcha on public forms (request_tournament.html).

Env:
  TURNSTILE_SITE_KEY    public, rendered into the page
  TURNSTILE_SECRET_KEY  private, used here to verify the token

Fails closed: with no secret configured, every submission is refused
(503) rather than silently letting bots through. For local development
Cloudflare's always-pass test keys work:
  TURNSTILE_SITE_KEY=1x00000000000000000000AA
  TURNSTILE_SECRET_KEY=1x0000000000000000000000000000000AA
Never deploy those: they accept every token.
"""
import logging
import os
from typing import Optional

import httpx
from fastapi import HTTPException, status

logger = logging.getLogger(__name__)

VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
MAX_TOKEN_LEN = 2048  # Cloudflare's documented maximum


def turnstile_site_key() -> str:
    return os.getenv("TURNSTILE_SITE_KEY", "")


def verify_turnstile(token: Optional[str], action: Optional[str] = None) -> None:
    """Raises HTTPException unless Cloudflare confirms the token. Tokens are
    single-use: the page must reset the widget after any failed submit."""
    secret = os.getenv("TURNSTILE_SECRET_KEY", "")
    if not secret:
        logger.error("TURNSTILE_SECRET_KEY is not set; refusing captcha-protected request")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="The form is temporarily unavailable. Please try again later.")

    token = (token or "").strip()
    if not token or len(token) > MAX_TOKEN_LEN:
        raise HTTPException(status_code=400, detail="Please complete the captcha.")

    try:
        res = httpx.post(VERIFY_URL, data={"secret": secret, "response": token}, timeout=10)
        result = res.json()
    except Exception:
        logger.exception("Turnstile verification request failed")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Couldn't verify the captcha. Please try again.")

    if not result.get("success"):
        logger.info("Turnstile rejected token: %s", result.get("error-codes"))
        raise HTTPException(status_code=400, detail="Captcha check failed. Please try again.")
    if action and result.get("action") != action:
        raise HTTPException(status_code=400, detail="Captcha check failed. Please try again.")
