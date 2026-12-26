from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from models import Bookmark
from pydantic import BaseModel, Field, HttpUrl
from sqlmodel import Session, select

from parbaked import current_user, get_session
from parbaked.auth.models import User

router = APIRouter()
Member = Annotated[User, Depends(current_user)]
DB = Annotated[Session, Depends(get_session)]


class BookmarkInput(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    url: HttpUrl
    note: str = Field(default="", max_length=500)


def bookmark_view(bookmark: Bookmark, user: User) -> dict:
    return {
        **bookmark.model_dump(exclude={"user_id"}),
        "can_delete": bookmark.user_id == user.id,
    }


@router.get("/")
def list_bookmarks(user: Member, db: DB) -> list[dict]:
    bookmarks = db.exec(select(Bookmark).order_by(Bookmark.id.desc())).all()
    return [bookmark_view(bookmark, user) for bookmark in bookmarks]


@router.post("/", status_code=201)
def create_bookmark(body: BookmarkInput, user: Member, db: DB) -> dict:
    bookmark = Bookmark(user_id=user.id, title=body.title, url=str(body.url), note=body.note)
    db.add(bookmark)
    db.commit()
    db.refresh(bookmark)
    return bookmark_view(bookmark, user)


@router.delete("/{bookmark_id}", status_code=204)
def delete_bookmark(bookmark_id: int, user: Member, db: DB) -> Response:
    bookmark = db.get(Bookmark, bookmark_id)
    if bookmark is None:
        raise HTTPException(404, "Bookmark not found")
    if bookmark.user_id != user.id:
        raise HTTPException(403, "Only the owner can delete this bookmark")
    db.delete(bookmark)
    db.commit()
    return Response(status_code=204)
