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
"""

from fastapi import APIRouter, Depends

from parbaked import current_user

# Example — uncomment to use a consumer-defined table from ``models.py``:
#
# from models import Note  # absolute, NOT ``from ..models import Note``

router = APIRouter()


@router.get("")
def view(user = Depends(current_user)):
    return {"email": user.email, "name": user.name}
