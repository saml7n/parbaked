"""Your app's root route.

Drop more ``.py`` files in this directory and parbaked auto-mounts each
module-level ``router`` at the path-derived prefix:

    routes/dashboard.py      ->  /dashboard
    routes/api/users.py      ->  /api/users

Gate a route on a logged-in active user with ``parbaked.current_user``
as a FastAPI dependency. Example::

    from fastapi import Depends
    from parbaked import current_user

    @router.get("/me")
    def me(user = Depends(current_user)):
        return {"email": user.email}
"""

from fastapi import APIRouter

router = APIRouter()


@router.get("/")
def home():
    return {
        "hello": "world",
        "next": [
            "POST /auth/signup with email + name + password",
            "Then click verify in the admin queue at /auth/admin",
        ],
    }
