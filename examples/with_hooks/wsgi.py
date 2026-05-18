"""ASGI entry point — wires hook callbacks into `create_app()`.

Run with:

    parbaked dev --app wsgi:app --no-reload

Or, under any production ASGI server:

    gunicorn -k uvicorn.workers.UvicornWorker wsgi:app --workers 1

`create_app()` still owns route discovery (routes/), models autoload,
auth, admin, DB, migrations — passing hook kwargs is the documented way
to add side effects without forking parbaked or going back to library
mode.
"""

from hooks import (
    notify_rejection,
    notify_slack,
    send_welcome_dm,
    track_signup,
)

from parbaked import create_app

app = create_app(
    on_signup=notify_slack,
    on_verify=track_signup,
    on_approve=send_welcome_dm,
    on_reject=notify_rejection,
)
