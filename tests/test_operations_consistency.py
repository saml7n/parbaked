"""#427: ``operations/`` layer is applied consistently across CLI / MCP / HTTP.

Pre-#427 only read-ops (``list_users``, ``email_status``, scaffold, deploy)
lived in :mod:`parbaked.operations`; write-ops (``approve_user``,
``reject_user``, ``request_password_reset``, ``admin_signin_request``)
still sat in :mod:`parbaked.auth.service` despite being cross-surface.
This test pins the consistent shape post-move:

1. The four cross-surface write-ops are now defined under
   ``parbaked.operations``.
2. :mod:`parbaked.auth.service` keeps a re-export shim so any code
   written against the pre-#427 import path still resolves — and the
   shim re-exports the SAME function objects (not copies / wrappers),
   so a caller cannot accidentally bypass any behaviour by importing
   via the legacy path.
"""

from __future__ import annotations

from parbaked.auth import service as auth_service
from parbaked.operations import admin as ops_admin
from parbaked.operations import users as ops_users


def test_approve_user_reexported_from_operations() -> None:
    """``from parbaked.auth.service import approve_user`` must resolve to
    the same function object now defined in
    :mod:`parbaked.operations.users`. Identity (not just equivalence)
    matters — a wrapping shim could silently drift in behaviour.
    """
    assert auth_service.approve_user is ops_users.approve_user


def test_reject_user_reexported_from_operations() -> None:
    """Symmetric to approve — see :func:`test_approve_user_reexported_from_operations`."""
    assert auth_service.reject_user is ops_users.reject_user


def test_request_password_reset_reexported_from_operations() -> None:
    """``request_password_reset`` is cross-surface (HTTP + CLI), now in
    ``operations/``. The service-layer shim must keep working."""
    assert auth_service.request_password_reset is ops_users.request_password_reset


def test_admin_signin_request_reexported_from_operations() -> None:
    """``admin_signin_request`` is cross-surface (CLI, MCP, HTTP), now in
    :mod:`parbaked.operations.admin`. The service-layer shim must keep
    working."""
    assert auth_service.admin_signin_request is ops_admin.admin_signin_request


def test_outcome_enums_reexported_from_operations() -> None:
    """Outcome enums travel with their functions — a caller importing
    ``ApproveOutcome`` from the legacy ``parbaked.auth.service`` must
    get the SAME class object the operations module defines, otherwise
    ``isinstance(x, ApproveOutcome)`` checks against the legacy import
    would silently fail for values returned by the new import path."""
    assert auth_service.ApproveOutcome is ops_users.ApproveOutcome
    assert auth_service.RejectOutcome is ops_users.RejectOutcome


def test_http_only_flows_stay_in_auth_service() -> None:
    """The Option A split: HTTP-only flows DO NOT move into ``operations/``.
    They only have one consumer (the route layer) and their signatures
    carry HTTP-specific signal (``BackgroundTasks``-friendly callable
    returns from ``signup_user`` / ``request_email_change``). Pinning
    this contract prevents a future overzealous refactor from sweeping
    them into ``operations/`` and re-introducing the framework-coupling
    #425 carved out.
    """
    # These must NOT be present under operations.* — the spec is
    # explicit that they stay in auth/service.py.
    assert not hasattr(ops_users, "signup_user")
    assert not hasattr(ops_users, "authenticate_user")
    assert not hasattr(ops_users, "delete_user")
    assert not hasattr(ops_users, "request_email_change")
    assert not hasattr(ops_users, "complete_email_change")
    # And they must still resolve via the service layer.
    assert callable(auth_service.signup_user)
    assert callable(auth_service.authenticate_user)
    assert callable(auth_service.delete_user)
    assert callable(auth_service.request_email_change)
    assert callable(auth_service.complete_email_change)
