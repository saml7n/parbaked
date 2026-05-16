"""Extending parbaked's schema with per-user app data.

parbaked owns the ``users`` table — don't subclass or redefine it. The right
pattern is a related table keyed on ``users.id`` via a foreign key.

Run:
    uv run uvicorn examples.per_user_data:app --reload
"""

from uuid import UUID

from fastapi import Depends, FastAPI
from pydantic import BaseModel
from sqlmodel import Field, Session, SQLModel

from parbaked import Parbaked
from parbaked.auth.models import User


class UserProfile(SQLModel, table=True):
    """Per-user app data. One row per User; FK on the user's UUID."""

    __tablename__ = "user_profiles"

    user_id: UUID = Field(foreign_key="users.id", primary_key=True)
    bio: str = ""
    favourite_colour: str = ""


class ProfileUpdate(BaseModel):
    bio: str
    favourite_colour: str


# Important: declare your own SQLModel tables BEFORE you instantiate `Parbaked`.
# `Parbaked()` calls `SQLModel.metadata.create_all`, which creates every
# registered table — including yours.
app = FastAPI()
parbaked = Parbaked(app)


@app.get("/profile")
def get_profile(
    user: User = Depends(parbaked.current_user),
    session: Session = Depends(parbaked.get_session),
) -> dict:
    profile = session.get(UserProfile, user.id)
    return {
        "email": user.email,
        "bio": profile.bio if profile else "",
        "favourite_colour": profile.favourite_colour if profile else "",
    }


@app.post("/profile")
def set_profile(
    body: ProfileUpdate,
    user: User = Depends(parbaked.current_user),
    session: Session = Depends(parbaked.get_session),
) -> dict:
    profile = session.get(UserProfile, user.id) or UserProfile(user_id=user.id)
    profile.bio = body.bio
    profile.favourite_colour = body.favourite_colour
    session.add(profile)
    session.commit()
    return {"ok": True}
