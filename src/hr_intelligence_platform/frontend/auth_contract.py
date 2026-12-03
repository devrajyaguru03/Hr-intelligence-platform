"""Shared nonsecret browser-session contract; no database or framework imports."""

SESSION_COOKIE = "__Host-hr_session"
PENDING_COOKIE = "__Host-hr_login"


def cookie_name(name: str, origin: str) -> str:
    """Use host-bound HTTPS cookies; allow ordinary cookies only for loopback HTTP."""
    return name if origin.startswith("https://") else name.removeprefix("__Host-")
