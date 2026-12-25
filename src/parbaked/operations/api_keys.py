"""Per-user scoped API key operations (#1028).

Framework-agnostic operations shared by the user self-service HTTP routes
(``/auth/me/api-keys``), the admin JSON API (``/admin/api/users/{email}/api-keys``),
and the CLI (``parbaked users api-keys ...``).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, inspect, update
from sqlmodel import Session, col, select

from parbaked._time import as_utc
from parbaked.auth.models import ApiKey, User, UserStatus
from parbaked.config import ParbakedConfig
from parbaked.logging import log_event

API_KEY_PREFIX = "pbk_"
API_KEY_DISPLAY_PREFIX_LEN = 12
MAX_SCOPES_PER_KEY = 32
MAX_SCOPES_STORAGE_LEN = 1000
_LAST_USED_THROTTLE_SECONDS = 60

SCOPE_RE = re.compile(r"^[a-z][a-z0-9:._-]{0,63}$")


class ApiKeyNotFoundError(LookupError):
    """Raised when an API key does not exist or is not owned by the caller."""


class ApiKeyLimitExceededError(ValueError):
    """Raised when a user has reached ``config.api_keys_max_per_user``."""


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return as_utc(dt).isoformat()


def _has_surrogate(value: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in value)


def _has_control_char(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def validate_key_name(name: str) -> str:
    """Validate and normalize an API key label."""
    if not isinstance(name, str):
        raise ValueError("API key name must be a string.")
    if _has_surrogate(name) or _has_control_char(name):
        raise ValueError("API key name contains invalid characters.")
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("API key name cannot be empty.")
    if len(cleaned) > 100:
        raise ValueError("API key name must be 100 characters or fewer.")
    return cleaned


def normalize_scopes(scopes: Iterable[str] | None) -> list[str]:
    """Validate, deduplicate, and sort a list of API key scopes."""
    if scopes is None:
        return []
    seen: set[str] = set()
    for raw in scopes:
        if not isinstance(raw, str):
            raise ValueError("Each scope must be a string.")
        if _has_surrogate(raw):
            raise ValueError("Scope contains invalid characters.")
        scope = raw.strip()
        if not SCOPE_RE.fullmatch(scope):
            raise ValueError(
                f"Invalid scope {raw!r}. Scopes must start with a lowercase letter "
                "and contain only lowercase letters, digits, ':', '.', '_', or '-'."
            )
        seen.add(scope)
    if len(seen) > MAX_SCOPES_PER_KEY:
        raise ValueError(f"At most {MAX_SCOPES_PER_KEY} scopes are allowed per API key.")
    result = sorted(seen)
    if len(",".join(result)) > MAX_SCOPES_STORAGE_LEN:
        raise ValueError("Combined scope list exceeds maximum storage length.")
    return result


def parse_scopes(raw: str | None) -> list[str]:
    """Parse a persisted comma-separated scope string into a list."""
    if not raw:
        return []
    return [part for part in raw.split(",") if part]


def hash_api_key(raw_key: str) -> str:
    """Return the SHA-256 hex digest of a raw API key."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def is_api_key_format(token: str) -> bool:
    """Return True if ``token`` carries the parbaked API key prefix."""
    return isinstance(token, str) and token.startswith(API_KEY_PREFIX)


def is_api_key_active(api_key: ApiKey, *, now: datetime | None = None) -> bool:
    """Return True if ``api_key`` is neither revoked nor expired."""
    if api_key.revoked_at is not None:
        return False
    if api_key.expires_at is None:
        return True
    current = now if now is not None else datetime.now(UTC)
    return as_utc(api_key.expires_at) > current


def api_key_view_dict(api_key: ApiKey, *, raw_key: str | None = None) -> dict:
    """Project an :class:`ApiKey` row into the canonical JSON envelope shape.

    ``raw_key`` is included ONLY when passed explicitly at creation time.
    """
    payload: dict = {
        "id": str(api_key.id),
        "name": api_key.name,
        "key_prefix": api_key.key_prefix,
        "scopes": parse_scopes(api_key.scopes),
        "created_at": _iso_utc(api_key.created_at),
        "expires_at": _iso_utc(api_key.expires_at),
        "last_used_at": _iso_utc(api_key.last_used_at),
        "revoked_at": _iso_utc(api_key.revoked_at),
        "active": is_api_key_active(api_key),
    }
    if raw_key is not None:
        payload["key"] = raw_key
    return payload


def _is_key_effective(
    api_key: ApiKey,
    *,
    now: datetime,
    user_revoked_at: datetime | None,
) -> bool:
    """Return True if ``api_key`` is active and not superseded by ``user.revoked_at``."""
    if not is_api_key_active(api_key, now=now):
        return False
    return not (
        user_revoked_at is not None and as_utc(api_key.created_at) <= as_utc(user_revoked_at)
    )


def create_api_key(
    session: Session,
    user: User,
    *,
    name: str,
    scopes: Iterable[str] | None = None,
    expires_in_days: int | None = None,
    config: ParbakedConfig,
    ip: str | None = None,
    via: str = "http",
) -> tuple[ApiKey, str]:
    """Mint a new scoped API key for ``user``.

    Returns ``(api_key_row, raw_key)``. The raw key is never persisted and
    cannot be retrieved again.
    """
    if user.status != UserStatus.active:
        raise ValueError(f"Cannot create API keys for a {user.status.value} account.")

    cleaned_name = validate_key_name(name)
    normalized_scopes = normalize_scopes(scopes)

    if expires_in_days is not None:
        if isinstance(expires_in_days, bool) or not isinstance(expires_in_days, int):
            raise ValueError("expires_in_days must be an integer.")
        if not 1 <= expires_in_days <= config.api_key_max_expiry_days:
            raise ValueError(
                f"API key expiry must be between 1 and {config.api_key_max_expiry_days} days."
            )

    now = datetime.now(UTC)
    if user.revoked_at is not None:
        revoked_utc = as_utc(user.revoked_at)
        if now <= revoked_utc:
            now = revoked_utc + timedelta(microseconds=1)
    existing = session.exec(
        select(ApiKey).where(ApiKey.user_id == user.id, col(ApiKey.revoked_at).is_(None))
    ).all()
    active_count = sum(
        1 for row in existing if _is_key_effective(row, now=now, user_revoked_at=user.revoked_at)
    )
    if active_count >= config.api_keys_max_per_user:
        raise ApiKeyLimitExceededError(
            f"Maximum of {config.api_keys_max_per_user} active API keys per user reached."
        )

    raw_key = f"{API_KEY_PREFIX}{secrets.token_urlsafe(32)}"
    key_prefix = raw_key[:API_KEY_DISPLAY_PREFIX_LEN]
    key_hash = hash_api_key(raw_key)
    expires_at = (
        now.replace(microsecond=0) + timedelta(days=expires_in_days)
        if expires_in_days is not None
        else None
    )

    api_key = ApiKey(
        user_id=user.id,
        name=cleaned_name,
        key_prefix=key_prefix,
        key_hash=key_hash,
        scopes=",".join(normalized_scopes),
        created_at=now,
        expires_at=expires_at,
    )
    session.add(api_key)
    # Flush acquires the SQLite write lock so concurrent provisioning or
    # account rejection cannot race past the active-status or per-user cap.
    session.flush()

    fresh_user = session.get(User, user.id, populate_existing=True)
    if fresh_user is None or fresh_user.status != UserStatus.active:
        session.rollback()
        status_label = fresh_user.status.value if fresh_user is not None else "deleted"
        raise ValueError(f"Cannot create API keys for a {status_label} account.")
    if fresh_user.revoked_at is not None and as_utc(api_key.created_at) <= as_utc(
        fresh_user.revoked_at
    ):
        session.rollback()
        raise ValueError("User credentials were revoked concurrently; retry key creation.")

    post_rows = session.exec(
        select(ApiKey).where(ApiKey.user_id == user.id, col(ApiKey.revoked_at).is_(None))
    ).all()
    post_active_count = sum(
        1
        for row in post_rows
        if _is_key_effective(row, now=now, user_revoked_at=fresh_user.revoked_at)
    )
    if post_active_count > config.api_keys_max_per_user:
        session.rollback()
        raise ApiKeyLimitExceededError(
            f"Maximum of {config.api_keys_max_per_user} active API keys per user reached."
        )

    session.commit()
    session.refresh(api_key)

    log_event(
        "api_key.created",
        redact_pii=config.log_redact_pii,
        user_id=str(user.id),
        email=user.email,
        ip=ip,
        extra={
            "key_id": str(api_key.id),
            "key_prefix": api_key.key_prefix,
            "scopes": normalized_scopes,
            "via": via,
        },
    )
    return api_key, raw_key


def list_api_keys(
    session: Session,
    user_id: UUID,
    *,
    include_revoked: bool = False,
) -> list[ApiKey]:
    """Return API keys owned by ``user_id``, newest first."""
    stmt = select(ApiKey).where(ApiKey.user_id == user_id)
    if not include_revoked:
        stmt = stmt.where(col(ApiKey.revoked_at).is_(None))
    stmt = stmt.order_by(col(ApiKey.created_at).desc())
    return list(session.exec(stmt).all())


def revoke_api_key(
    session: Session,
    *,
    key_id: UUID,
    user_id: UUID | None = None,
    config: ParbakedConfig,
    ip: str | None = None,
    via: str = "http",
) -> tuple[ApiKey, bool]:
    """Revoke an API key. Idempotent — revoking an already-revoked key returns ``changed=False``.

    When ``user_id`` is provided, keys owned by other users raise
    :class:`ApiKeyNotFoundError` (404) rather than leaking existence.
    """
    api_key = session.get(ApiKey, key_id)
    if api_key is None or (user_id is not None and api_key.user_id != user_id):
        raise ApiKeyNotFoundError("API key not found.")

    if api_key.revoked_at is not None:
        return api_key, False

    revoked_ts = datetime.now(UTC)
    created_utc = as_utc(api_key.created_at)
    if revoked_ts < created_utc:
        revoked_ts = created_utc
    result = session.exec(
        update(ApiKey)
        .where(ApiKey.id == api_key.id, col(ApiKey.revoked_at).is_(None))
        .values(revoked_at=revoked_ts)
    )
    session.commit()
    session.refresh(api_key)
    if not result.rowcount:
        return api_key, False

    log_event(
        "api_key.revoked",
        redact_pii=config.log_redact_pii,
        user_id=str(api_key.user_id),
        ip=ip,
        extra={
            "key_id": str(api_key.id),
            "key_prefix": api_key.key_prefix,
            "via": via,
        },
    )
    return api_key, True


def _has_api_keys_table(session: Session) -> bool:
    """Return True if ``_parbaked_api_keys`` exists in the bound database.

    Allows lifecycle helpers (reject, password reset, GDPR delete) to run
    cleanly on pre-014 databases before migration 014 has been applied.
    """
    return inspect(session.get_bind()).has_table(ApiKey.__tablename__)


def revoke_all_user_api_keys(
    session: Session,
    user_id: UUID,
    *,
    now: datetime | None = None,
    commit: bool = True,
) -> int:
    """Revoke every active (non-revoked, non-expired) API key for ``user_id``."""
    if not _has_api_keys_table(session):
        return 0
    timestamp = now or datetime.now(UTC)
    candidates = session.exec(
        select(ApiKey).where(ApiKey.user_id == user_id, col(ApiKey.revoked_at).is_(None))
    ).all()
    active_ids = [row.id for row in candidates if is_api_key_active(row, now=timestamp)]
    if not active_ids:
        return 0
    result = session.exec(
        update(ApiKey)
        .where(col(ApiKey.id).in_(active_ids), col(ApiKey.revoked_at).is_(None))
        .values(revoked_at=timestamp)
    )
    if commit:
        session.commit()
    return int(result.rowcount or 0)


def delete_user_api_keys(
    session: Session,
    user_id: UUID,
    *,
    commit: bool = True,
) -> int:
    """Permanently delete every API key belonging to ``user_id`` (GDPR erasure)."""
    if not _has_api_keys_table(session):
        return 0
    result = session.exec(delete(ApiKey).where(ApiKey.user_id == user_id))
    if commit:
        session.commit()
    return int(result.rowcount or 0)


def touch_api_key_last_used(
    session: Session,
    api_key: ApiKey,
    *,
    now: datetime | None = None,
    user: User | None = None,
) -> None:
    """Stamp ``last_used_at`` (throttled to once per minute) after authorization succeeds."""
    current = now or datetime.now(UTC)
    created_utc = as_utc(api_key.created_at)
    if current < created_utc:
        current = created_utc
    should_touch = (
        api_key.last_used_at is None
        or (current - as_utc(api_key.last_used_at)).total_seconds() >= _LAST_USED_THROTTLE_SECONDS
    )
    if should_touch:
        api_key.last_used_at = current
        session.add(api_key)
        session.commit()
        session.refresh(api_key)
        if user is not None:
            session.refresh(user)


def authenticate_api_key(
    session: Session,
    raw_key: str,
    *,
    touch_last_used: bool = True,
) -> tuple[ApiKey, User] | None:
    """Resolve ``raw_key`` to ``(api_key, user)`` if valid, unrevoked, and unexpired.

    Returns ``None`` on any invalid, malformed, revoked, expired, or orphaned key,
    or any key minted at or before ``user.revoked_at`` (password reset, rejection,
    or email change). Callers are responsible for checking
    ``user.status == UserStatus.active`` (403) and required scopes (403).
    """
    if not is_api_key_format(raw_key) or len(raw_key) > 128 or _has_surrogate(raw_key):
        return None
    if not raw_key.isascii():
        return None

    digest = hash_api_key(raw_key)
    api_key = session.exec(select(ApiKey).where(ApiKey.key_hash == digest)).first()
    if api_key is None or not hmac.compare_digest(api_key.key_hash, digest):
        return None

    now = datetime.now(UTC)
    if not is_api_key_active(api_key, now=now):
        return None

    user = session.get(User, api_key.user_id)
    if user is None:
        return None

    if user.revoked_at is not None and as_utc(api_key.created_at) <= as_utc(user.revoked_at):
        return None

    if touch_last_used and user.status == UserStatus.active:
        touch_api_key_last_used(session, api_key, now=now, user=user)

    return api_key, user
