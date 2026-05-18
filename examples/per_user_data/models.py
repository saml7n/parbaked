"""Per-user app data.

parbaked owns the `users` table — don't subclass or redefine it. The right
pattern is a related table keyed on `users.id` via a foreign key.

This module is auto-imported by `parbaked.runtime.create_app()` before
`SQLModel.metadata.create_all` runs, so `UserProfile` is registered
with metadata in time to actually be created (#122).
"""

from uuid import UUID

from sqlmodel import Field, SQLModel


class UserProfile(SQLModel, table=True):
    """One row per User; FK on the user's UUID is the primary key."""

    __tablename__ = "user_profiles"

    user_id: UUID = Field(foreign_key="users.id", primary_key=True)
    bio: str = ""
    favourite_colour: str = ""
