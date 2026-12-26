from models import Rsvp
from sqlalchemy import delete


def on_delete(user) -> None:
    from parbaked import session_scope

    with session_scope() as session:
        session.execute(delete(Rsvp).where(Rsvp.user_id == user.id))
