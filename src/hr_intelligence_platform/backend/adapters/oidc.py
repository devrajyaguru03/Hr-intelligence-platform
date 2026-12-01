"""Bounded OIDC access-token verification against a deployment-controlled JWKS URL."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

import httpx
import jwt
from pydantic import ValidationError

from ..application.auth import MAX_TOKEN_BYTES
from ..domain.errors import AuthenticationRequired, ProviderUnavailable
from ..domain.identity import VerifiedIdentity

MAX_JWKS_BYTES = 65536
MAX_SIGNING_KEYS = 32
KEY_TTL_SECONDS = 300
REFRESH_COOLDOWN_SECONDS = 30


class IdentityConfigurationError(ValueError):
    """Identity configuration is incomplete or unsafe; messages never echo values."""


@dataclass(frozen=True, slots=True)
class OidcConfig:
    """Trusted provider endpoints and API audience; only RS256 access tokens are accepted."""

    issuer: str
    audience: str
    jwks_url: str

    def __post_init__(self) -> None:
        """Reject non-HTTPS endpoints, credentials, fragments and invalid audience."""
        for value in (self.issuer, self.jwks_url):
            try:
                url = urlsplit(value)
                valid = (len(value) <= 2048 and value.isascii() and not any(
                    char.isspace() or ord(char) < 32 for char in value
                ) and url.scheme == "https" and bool(url.hostname) and not url.username
                    and not url.password and not url.fragment and url.port in (None, 443))
            except ValueError:
                valid = False
            if not valid:
                raise IdentityConfigurationError("Identity endpoints must use trusted HTTPS")
        if not self.audience or len(self.audience) > 2048 or self.audience.strip() != self.audience:
            raise IdentityConfigurationError("Invalid identity audience configuration")


def oidc_config_from_environment(environment: Mapping[str, str]) -> OidcConfig | None:
    """Load nonsecret identity settings; reject partial setup and never echo values."""
    names = ("HR_OIDC_ISSUER", "HR_OIDC_AUDIENCE", "HR_OIDC_JWKS_URL")
    if not any(name in environment for name in names):
        return None
    values = tuple(environment.get(name, "") for name in names)
    if not all(values):
        raise IdentityConfigurationError("Configure all three HR_OIDC identity settings")
    return OidcConfig(*values)


class OidcVerifier:
    """Verify signatures/claims using a bounded, synchronized, expiring public-key cache."""

    def __init__(self, config: OidcConfig, client: httpx.Client, *,
                 clock: Callable[[], float] = monotonic) -> None:
        """Inject trusted config, an owned HTTP client and a monotonic testable clock."""
        self._config = config
        self._client = client
        self._clock = clock
        self._lock = Lock()
        self._keys: dict[str, jwt.PyJWK] = {}
        self._expires_at = 0.0
        self._next_refresh = 0.0

    def verify(self, token: str) -> VerifiedIdentity:
        """Return verified issuer/subject; reject invalid tokens or unavailable key services."""
        try:
            if not token.isascii() or not 0 < len(token) <= MAX_TOKEN_BYTES:
                raise AuthenticationRequired()
            header = jwt.get_unverified_header(token)
            kid = header.get("kid")
            if (header.get("alg") != "RS256" or not isinstance(kid, str)
                    or not 0 < len(kid) <= 128 or header.get("crit")
                    or any(name in header for name in ("jku", "x5u", "jwk"))):
                raise AuthenticationRequired()
            key = self._signing_key(kid)
            claims = jwt.decode(
                token, key, algorithms=["RS256"], issuer=self._config.issuer,
                audience=self._config.audience,
                options={"require": ["iss", "sub", "aud", "exp", "iat"],
                         "strict_aud": True},
            )
            # JWT libraries accept some coercible claim values. This boundary does not.
            if (not isinstance(claims["sub"], str) or not claims["sub"].strip()
                    or any(type(claims[name]) is not int for name in ("exp", "iat"))
                    or claims["exp"] <= claims["iat"]
                    or ("nbf" in claims and type(claims["nbf"]) is not int)):
                raise AuthenticationRequired()
            return VerifiedIdentity(issuer=claims["iss"], subject=claims["sub"])
        except (jwt.PyJWTError, ValidationError, ValueError, TypeError, KeyError,
                OverflowError, RecursionError):
            raise AuthenticationRequired() from None

    def _signing_key(self, kid: str) -> jwt.PyJWK:
        if not self._lock.acquire(timeout=5.0):
            raise ProviderUnavailable()
        try:
            now = self._clock()
            if now < self._expires_at and kid in self._keys:
                return self._keys[kid]
            if now < self._next_refresh:
                if now >= self._expires_at:
                    raise ProviderUnavailable()
                raise AuthenticationRequired()
            # Unknown kid attempts and outages cannot cause an unbounded request storm.
            self._next_refresh = now + REFRESH_COOLDOWN_SECONDS
            keys = self._fetch_keys()
            self._keys = keys
            self._expires_at = self._clock() + KEY_TTL_SECONDS
            if kid not in keys:
                raise AuthenticationRequired()
            return keys[kid]
        finally:
            self._lock.release()

    def _fetch_keys(self) -> dict[str, jwt.PyJWK]:
        try:
            with self._client.stream("GET", self._config.jwks_url,
                                     headers={"Accept-Encoding": "identity"},
                                     follow_redirects=False, timeout=5.0) as response:
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ProviderUnavailable()
                content = bytearray()
                deadline = self._clock() + 5.0
                for chunk in response.iter_bytes(chunk_size=4096):
                    content.extend(chunk)
                    if len(content) > MAX_JWKS_BYTES or self._clock() >= deadline:
                        raise ProviderUnavailable()
            payload = json.loads(content)
            raw_keys = payload["keys"]
            if not isinstance(raw_keys, list) or not 0 < len(raw_keys) <= MAX_SIGNING_KEYS:
                raise ProviderUnavailable()
            keys = {}
            for raw in raw_keys:
                if not isinstance(raw, dict):
                    raise ProviderUnavailable()
                if (raw.get("kty") != "RSA" or raw.get("use", "sig") != "sig"
                        or raw.get("alg", "RS256") != "RS256"):
                    continue
                kid = raw.get("kid")
                if (not isinstance(kid, str) or not 0 < len(kid) <= 128 or kid in keys
                        or any(name in raw for name in ("d", "p", "q", "dp", "dq", "qi"))
                        or ("key_ops" in raw and raw["key_ops"] != ["verify"])):
                    raise ProviderUnavailable()
                key = jwt.PyJWK.from_dict(raw, algorithm="RS256")
                if not 2048 <= key.key.key_size <= 4096:
                    raise ProviderUnavailable()
                keys[kid] = key
            if not keys:
                raise ProviderUnavailable()
            return keys
        except (httpx.HTTPError, jwt.PyJWTError, ValueError, TypeError, KeyError,
                AttributeError, OverflowError, RecursionError):
            raise ProviderUnavailable() from None
