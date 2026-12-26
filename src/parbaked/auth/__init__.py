"""Auth module: User model, password hashing, JWT, approval tokens, FastAPI router."""

from parbaked.auth.deps import make_current_user
from parbaked.auth.models import User, UserStatus
from parbaked.auth.ratelimit import ratelimit
from parbaked.auth.require import require_admin, require_scopes
from parbaked.auth.router import build_auth_router

__all__ = [
    "User",
    "UserStatus",
    "build_auth_router",
    "make_current_user",
    "ratelimit",
    "require_admin",
    "require_scopes",
]
