"""ASGI entry point — wires a custom Templates instance into `create_app()`.

Run with:

    parbaked dev --app wsgi:app --no-reload

`create_app()` still owns route discovery, models autoload, auth,
admin, DB, migrations. Passing `templates=` is the documented way to
override the email copy without forking parbaked or going back to
library mode.
"""

from templates import templates

from parbaked import create_app

app = create_app(templates=templates)
