"""Protected route — `Depends(current_user)` makes the gating explicit.

`current_user` raises:
- 401 if no Authorization header / bad token
- 403 if the user isn't `active` (still pending, rejected, or unverified)
- the User row otherwise

Path-to-prefix rule: `routes/profile.py` → `/profile`.

Hit it with:

    curl http://localhost:8000/profile \
        -H "Authorization: Bearer <token-from-POST-/auth/login>"
"""

from fastapi import APIRouter, Depends

from parbaked import current_user
from parbaked.auth.models import User

router = APIRouter()


@router.get("")
def profile(user: User = Depends(current_user)) -> dict:
    return {
        "id": str(user.id),
        "email": user.email,
        "name": user.name,
    }
