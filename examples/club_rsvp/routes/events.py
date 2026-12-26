from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import date
from typing import Annotated, Protocol
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security.utils import get_authorization_scheme_param
from models import Event, Rsvp, RsvpStatus
from pydantic import BaseModel, Field
from sqlalchemy.dialects.sqlite import insert
from sqlmodel import Session, select

from parbaked import current_user, require_admin

router = APIRouter()


class MemberIdentity(Protocol):
    id: UUID


def get_session(request: Request) -> Iterator[Session]:
    state = request.app.state
    with Session(getattr(state, "parbaked", state).engine) as session:
        yield session


def require_event_admin(request: Request, _claims: Annotated[dict, Depends(require_admin)]) -> None:
    scheme, credential = get_authorization_scheme_param(request.headers.get("authorization"))
    if not (scheme.lower() == "bearer" and credential) and (
        request.headers.get("sec-fetch-site") != "same-origin"
    ):
        raise HTTPException(403, "Event creation requires a same-origin admin request")


Member = Annotated[MemberIdentity, Depends(current_user)]
DB = Annotated[Session, Depends(get_session)]


class EventInput(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    day: date


class RsvpInput(BaseModel):
    status: RsvpStatus


@router.get("/")
def list_events(user: Member, db: DB) -> list[dict]:
    events = db.exec(select(Event).order_by(Event.day, Event.id)).all()
    counts = defaultdict(Counter)
    mine = {}
    for rsvp in db.exec(select(Rsvp)):
        counts[rsvp.event_id][rsvp.status] += 1
        if rsvp.user_id == user.id:
            mine[rsvp.event_id] = rsvp.status
    return [
        {
            **event.model_dump(),
            "counts": {status: counts[event.id][status] for status in ("going", "maybe", "no")},
            "my_status": mine.get(event.id),
        }
        for event in events
    ]


@router.post("/", status_code=201, dependencies=[Depends(require_event_admin)])
def create_event(body: EventInput, db: DB) -> Event:
    event = Event(**body.model_dump())
    db.add(event)
    db.commit()
    db.refresh(event)
    return event


@router.post("/{event_id}/rsvp")
def set_rsvp(event_id: int, body: RsvpInput, user: Member, db: DB) -> dict:
    if db.get(Event, event_id) is None:
        raise HTTPException(404, "Event not found")
    statement = insert(Rsvp).values(event_id=event_id, user_id=user.id, status=body.status)
    db.execute(
        statement.on_conflict_do_update(
            index_elements=["event_id", "user_id"], set_={"status": body.status}
        )
    )
    db.commit()
    return {"status": body.status}
