"""Server-to-server credential lookup; browser receives only an opaque handle."""

from dataclasses import dataclass, field
import os

import httpx
from pydantic import BaseModel, ConfigDict, Field

from .api_client import ClientError, MAX_RESPONSE_BYTES, validate_base_url


class AccessSession(BaseModel):
    """Secret-bearing internal response; never display or persist this model."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    token: str = Field(min_length=1, max_length=16384, repr=False)


@dataclass(frozen=True)
class FrontendSettings:
    """Validated deployment destinations and an internal service credential."""

    api_url: str
    login_url: str
    service_secret: str = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "api_url", validate_base_url(self.api_url))
        object.__setattr__(self, "login_url", validate_base_url(self.login_url))
        if (not 32 <= len(self.service_secret) <= 128 or not self.service_secret.isascii()
                or any(c.isspace() or ord(c) < 32 for c in self.service_secret)):
            raise ValueError("Configure a strong internal service secret.")

    @classmethod
    def from_environment(cls) -> "FrontendSettings":
        """Load destinations and credential without reading local secret files."""
        try:
            return cls(os.environ["HR_API_URL"], os.environ["HR_LOGIN_PUBLIC_URL"],
                       os.environ["HR_LOGIN_SERVICE_SECRET"])
        except (KeyError, ValueError):
            raise ValueError("Frontend configuration is missing or invalid.") from None


def lookup_session(settings: FrontendSettings, handle: str, *, logout: bool = False,
                   transport: httpx.BaseTransport | None = None) -> AccessSession | None:
    """Resolve/revoke credentials with bounded I/O; raise safe ClientError on failure."""
    if not 32 <= len(handle) <= 128:
        raise ClientError(401)
    path = "/internal/logout" if logout else "/internal/session"
    try:
        with httpx.Client(base_url=settings.login_url, timeout=5, follow_redirects=False,
                          trust_env=False, transport=transport) as client:
            with client.stream("POST", path, json={"handle": handle},
                    headers={"Authorization": "Bearer " + settings.service_secret}) as response:
                if response.status_code != 200:
                    raise ClientError(401 if response.status_code in {401, 403} else 503)
                body = bytearray()
                for part in response.iter_bytes():
                    if len(body) + len(part) > MAX_RESPONSE_BYTES:
                        raise ClientError(503)
                    body.extend(part)
                if logout:
                    return None
                return AccessSession.model_validate_json(body)
    except (httpx.HTTPError, ValueError):
        raise ClientError(503) from None
