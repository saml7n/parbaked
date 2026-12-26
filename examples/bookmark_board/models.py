from datetime import UTC, datetime
from uuid import UUID

from sqlmodel import Field, SQLModel


class Bookmark(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    user_id: UUID = Field(foreign_key="users.id", ondelete="CASCADE")
    title: str
    url: str
    note: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
