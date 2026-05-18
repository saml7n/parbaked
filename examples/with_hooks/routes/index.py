"""Trivial gated route — just to give you something to hit after signup
so the on_signup / on_verify / on_approve callbacks have a reason to fire.
"""

from fastapi import APIRouter, Depends

from parbaked import current_user

router = APIRouter()


@router.get("")
def hello(user=Depends(current_user)) -> dict:
    return {"hello": user.name}
