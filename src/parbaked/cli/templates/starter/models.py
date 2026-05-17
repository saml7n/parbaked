"""Your app's SQLModel tables go here.

parbaked owns the ``users`` table. For per-user data, define a related
table keyed on ``users.id``::

    from uuid import UUID
    from sqlmodel import Field, SQLModel

    class Note(SQLModel, table=True):
        id: int | None = Field(default=None, primary_key=True)
        user_id: UUID = Field(foreign_key="users.id")
        body: str

Tables defined here are picked up automatically on boot — no manual
``create_all`` or migration calls.
"""
