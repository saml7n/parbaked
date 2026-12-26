from models import Bookmark
from sqlalchemy import delete


def on_delete(user) -> None:
    from parbaked import session_scope

    with session_scope() as session:
        session.execute(delete(Bookmark).where(Bookmark.user_id == user.id))
