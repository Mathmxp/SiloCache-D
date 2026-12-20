"""Authentication routes for SiloCache-D Web UI."""

import logging

from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse

from web.config import templates
from web.services.auth_service import get_auth_service

logger = logging.getLogger(__name__)

router = APIRouter()

def _is_safe_redirect(url: str) -> bool:
    """Validate that redirect target is a local path (prevents open redirect)."""
    if not url or not url.startswith("/"):
        return False
    if url.startswith("//") or url.startswith("/\\"):
        return False
    return True


def _get_client_ip(request: Request) -> str:
    """Extract client IP from request (respects X-Forwarded-For)."""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    """Render login page."""
    auth_service = get_auth_service()
    safe_next = next if _is_safe_redirect(next) else "/"

    # If auth is disabled, redirect to home
    if not auth_service.is_auth_enabled():
        return RedirectResponse(url="/", status_code=302)

    # If already authenticated, redirect
    session_token = request.cookies.get("plexcache_session")
    if session_token and auth_service.validate_session(session_token):
        return RedirectResponse(url=safe_next, status_code=302)

    settings = auth_service._load_settings()
    password_enabled = settings.get("auth_password_enabled", False)

    return templates.TemplateResponse(
        request,
        "auth/login.html",
        {
            "next_url": safe_next,
            "password_enabled": password_enabled,
            "error": None,
        },
    )


@router.post("/login/password")
def password_login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    remember_me: bool = Form(False),
    next_url: str = Form("/"),
):
    """Password-based login (rate limited)."""
    auth_service = get_auth_service()
    client_ip = _get_client_ip(request)
    safe_next = next_url if _is_safe_redirect(next_url) else "/"

    # Check rate limit
    allowed, retry_after = auth_service.check_rate_limit(client_ip)
    if not allowed:
        settings = auth_service._load_settings()
        return templates.TemplateResponse(
            request,
            "auth/login.html",
            {
                "next_url": safe_next,
                "password_enabled": settings.get("auth_password_enabled", False),
                "error": f"Too many login attempts. Try again in {retry_after} seconds.",
            },
            status_code=429,
        )

    # Validate credentials
    if auth_service.validate_password(username, password):
        auth_service.record_login_attempt(client_ip, True)
        settings = auth_service._load_settings()
        session_token = auth_service.create_session(
            plex_id=settings.get("auth_admin_plex_id", "password-user"),
            username=username,
            remember_me=remember_me,
        )

        response = RedirectResponse(url=safe_next, status_code=302)
        response.set_cookie(
            key="plexcache_session",
            value=session_token,
            max_age=auth_service.get_session_ttl(remember_me),
            httponly=True,
            samesite="lax",
            secure=str(request.url.scheme) == "https",
            path="/",
        )
        return response

    auth_service.record_login_attempt(client_ip, False)
    settings = auth_service._load_settings()
    return templates.TemplateResponse(
        request,
        "auth/login.html",
        {
            "next_url": safe_next,
            "password_enabled": settings.get("auth_password_enabled", False),
            "error": "Invalid username or password",
        },
        status_code=401,
    )


@router.post("/logout")
def logout(request: Request):
    """Destroy session and redirect to login."""
    auth_service = get_auth_service()
    session_token = request.cookies.get("plexcache_session")
    if session_token:
        auth_service.destroy_session(session_token)

    response = RedirectResponse(url="/auth/login", status_code=302)
    response.delete_cookie(key="plexcache_session", path="/")
    return response


# --- Self-Service Auth Link (Tier 2b) ---
