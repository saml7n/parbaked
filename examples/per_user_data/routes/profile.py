"""Read/write the per-user `UserProfile` sidecar table.

The route gets a SQLModel `Session` from `get_session` — bound to the
same engine the auth routes use, so the FK to `users.id` resolves
correctly without any wiring on your part.

Path-to-prefix rule: `routes/profile.py` → `/profile`.
"""

from fastapi import APIRouter, Depends
from models import UserProfile  # noqa: E402 — autoloaded by create_app()
from pydantic import BaseModel
from sqlmodel import Session

from parbaked import current_user, get_session
from parbaked.auth.models import User

router = APIRouter()


class ProfileUpdate(BaseModel):
    bio: str
    favourite_colour: str


@router.get("")
def get_profile(
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
) -> dict:
    profile = session.get(UserProfile, user.id)
    return {
        "email": user.email,
        "bio": profile.bio if profile else "",
        "favourite_colour": profile.favourite_colour if profile else "",
    }


@router.post("")
def set_profile(
    body: ProfileUpdate,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
) -> dict:
    profile = session.get(UserProfile, user.id) or UserProfile(user_id=user.id)
    profile.bio = body.bio
    profile.favourite_colour = body.favourite_colour
    session.add(profile)
    session.commit()
    return {"ok": True}
