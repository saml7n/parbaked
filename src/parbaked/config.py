"""Runtime configuration for parbaked.

All settings are driven by environment variables prefixed with ``PARBAKED_``.
The consumer can either let parbaked read its own env vars, or pass an
explicit ``ParbakedConfig`` instance into :func:`build_auth_router`.
"""

from __future__ import annotations

from typing import Literal

from pydantic import EmailStr, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class ParbakedConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PARBAKED_",
        env_file=".env",
        extra="ignore",
        case_sensitive=False,
    )

    # ---- Branding -------------------------------------------------------
    app_name: str = Field(default="My App", description="Used in email subjects and bodies")
    app_url: str = Field(
        default="http://localhost:8000",
        description="Public base URL — used to build approval magic links",
    )

    # ---- Auth secrets ---------------------------------------------------
    jwt_secret: str = Field(
        default="",
        description=(
            "HMAC secret for JWT signing. MUST be set in production. "
            "If empty, a random key is generated at startup (sessions reset on restart)."
        ),
    )
    jwt_algorithm: str = Field(default="HS256")
    jwt_expiry_days: int = Field(default=7)

    approval_token_secret: str = Field(
        default="",
        description=(
            "HMAC secret for admin approval magic links. Falls back to "
            "``jwt_secret`` if unset, but a separate secret is recommended."
        ),
    )
    approval_token_expiry_hours: int = Field(default=72)

    # ---- Admin ----------------------------------------------------------
    admin_email: EmailStr | None = Field(
        default=None,
        description="Where signup-approval emails are sent. Required for the approval flow.",
    )

    # ---- Email transport -----------------------------------------------
    email_transport: Literal["console", "smtp", "resend", "sendgrid"] = Field(
        default="console",
        description=(
            "``console`` prints emails to stdout (dev). ``smtp``, ``resend``, "
            "``sendgrid`` actually send. Each requires its own creds (see below)."
        ),
    )
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = Field(
        default="",
        description="From address for outbound emails. Defaults to ``smtp_user`` if unset.",
    )
    smtp_starttls: bool = True

    resend_api_key: str = Field(default="", description="Required when email_transport=resend")
    sendgrid_api_key: str = Field(
        default="", description="Required when email_transport=sendgrid"
    )

    # ---- Rate limiting --------------------------------------------------
    ratelimit_signup: str = Field(default="5/minute", description="Per-IP limit on /auth/signup")
    ratelimit_login: str = Field(default="10/minute", description="Per-IP limit on /auth/login")
    ratelimit_global: str = Field(
        default="100/minute",
        description="Default per-IP limit applied to all parbaked routes",
    )

    def effective_approval_secret(self) -> str:
        """Return the secret used to sign approval tokens (fallback chain)."""
        return self.approval_token_secret or self.jwt_secret

    def effective_smtp_from(self) -> str:
        return self.smtp_from or self.smtp_user
