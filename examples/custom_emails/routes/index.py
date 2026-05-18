"""Trivial gated route — just so this is a complete runnable project.

The point of this example is `templates.py` + `wsgi.py`, not the route.
"""

from fastapi import APIRouter, Depends

from parbaked import current_user

router = APIRouter()


@router.get("")
def hello(user=Depends(current_user)) -> dict:
    return {"hello": user.name}
