"""Explicit authentication-mode selection shared by both composition roots."""

from collections.abc import Mapping
from typing import Literal


def auth_mode(environment: Mapping[str, str]) -> Literal["oidc", "employee"]:
    """Return the configured mode, raising ValueError for unknown settings."""
    mode = environment.get("HR_AUTH_MODE", "oidc")
    if mode not in {"oidc", "employee"}:
        raise ValueError("HR_AUTH_MODE must be oidc or employee")
    return mode
