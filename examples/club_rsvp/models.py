from datetime import date
from typing import Literal
from uuid import UUID

from sqlmodel import Field, SQLModel

RsvpStatus = Literal["going", "maybe", "no"]


class Event(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    day: date


class Rsvp(SQLModel, table=True):
    event_id: int = Field(foreign_key="event.id", ondelete="CASCADE", primary_key=True)
    user_id: UUID = Field(foreign_key="users.id", ondelete="CASCADE", primary_key=True)
    status: str
