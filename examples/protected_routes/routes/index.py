"""Public landing route — no auth required.

Path-to-prefix rule: `routes/index.py` → `/`.
"""

from fastapi import APIRouter

router = APIRouter()


@router.get("")
def home() -> dict:
    return {"hello": "world (this route is public)"}
