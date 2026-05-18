"""The smallest useful route: gated on `current_user`, returns a greeting.

The kernel runtime auto-discovers this file from `routes/`:

    routes/index.py  → mounted at "/"

Run from this directory:

    parbaked dev

Then open http://localhost:8000/auth/signup, approve yourself at
/auth/admin (password printed in the boot banner), log in via
POST /auth/login, and hit `/` with the returned token as a Bearer header.
"""

from fastapi import APIRouter, Depends

from parbaked import current_user

router = APIRouter()


@router.get("")
def hello(user=Depends(current_user)) -> dict:
    return {"ok": True, "hello": user.name}
