"""Self-service profile input with no caller-controlled permission fields."""

from pydantic import Field, field_validator
from . import Contract


class Signup(Contract):
    """Bounded private profile and password for an isolated new workspace."""

    email: str = Field(min_length=3, max_length=254, repr=False)
    name: str = Field(min_length=1, max_length=120, repr=False)
    company: str = Field(min_length=1, max_length=120, repr=False)
    job_role: str = Field(default="", max_length=120, repr=False)
    password: str = Field(min_length=15, max_length=128, repr=False)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        """Accept a bounded ASCII email identifier and normalize it consistently."""
        value = value.strip().lower()
        if (not value.isascii() or value.count("@") != 1 or
                any(c.isspace() or ord(c) < 33 for c in value)):
            raise ValueError("Invalid email")
        local, domain = value.split("@")
        if not local or not domain or "." not in domain:
            raise ValueError("Invalid email")
        return value

    @field_validator("name", "company", "job_role")
    @classmethod
    def normalize_profile(cls, value: str) -> str:
        """Reject control characters and empty required profile values."""
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("Invalid profile")
        if not value.strip() and value:
            raise ValueError("Invalid profile")
        return value.strip()
