"""Example route. Files starting with _ are skipped by route discovery.
Rename to ``me.py`` (or anything without a leading _) to mount at /me/.

Imports inside route files: use **absolute imports**
(``from models import Note``), not sibling-relative
(``from ..models import Note``). Route files are autoloaded under
the internal ``parbaked_routes.*`` namespace via
``importlib.util.spec_from_file_location``; that namespace has no
real parent package in ``sys.modules``, so ``from ..xxx`` raises
``attempted relative import beyond top-level package`` at boot.
The scaffold ships ``models.py`` / ``hooks.py`` at project root —
import them by bare module name. See AGENTS.md "Routes" for the
full rule.

Route file names are Python identifiers, not URL slugs.
``tool_add_route('/foo-bar')`` (the MCP tool — route-adding has no
CLI verb; create files in ``routes/`` directly from the shell)
rejects the hyphen with a 422-shaped error — use ``/foo_bar``
instead. Route files autoload via Python module imports, so the
name must be a valid identifier: lowercase letters, digits, and
underscores; no hyphens, no dots, no leading digit.

Per-route rate limiting: apply ``@ratelimit("5/minute")`` to gate a
route on the same per-IP slowapi bucket family the kernel uses.
The argument is the standard slowapi rate-limit string; semantics
are explicit — ``"5/minute"`` means up to 5 requests in the minute
window, the 6th gets 429. The decorated handler MUST declare a
``request: Request`` parameter — slowapi reads the client IP off it
to key the bucket, and the route fails to start without it.

    from fastapi import Request

    from parbaked import ratelimit

    @router.post("")
    @ratelimit("5/minute")  # 5/min per IP; the 6th in window → 429
    def submit(request: Request, ...): ...

Custom admin-gated routes: depend on ``require_admin`` from the
public surface to gate a consumer route on either an
``Authorization: Bearer <jwt>`` admin token or the admin session
cookie minted by ``/auth/admin/login`` (post-#873):

    from parbaked import require_admin

    @router.get("/stats")
    def admin_stats(claims: dict = Depends(require_admin)):
        return {"signed_in_as": claims["sub"]}

``require_admin`` validates the audience-scoped JWT + checks the
revocation table; raises ``HTTPException(401)`` on missing /
forged / expired / wrong-app / revoked credentials and ``403`` on
valid non-admin user Bearer JWTs. Returns the decoded claims dict
on success.
"""

from fastapi import APIRouter, Depends

from parbaked import current_user

# Example — uncomment to use a consumer-defined table from ``models.py``:
#
# from models import Note  # absolute, NOT ``from ..models import Note``

router = APIRouter()


@router.get("")
def view(user=Depends(current_user)):
    return {"email": user.email, "name": user.name}
