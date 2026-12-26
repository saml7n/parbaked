# Club RSVP

See upcoming club events and let the group know if you can make it. Members can change an RSVP at any time. Only an admin can create events.

## Run locally

From this directory, with Python 3.11+ and [uv](https://docs.astral.sh/uv/):

```sh
uv run --no-project --with-requirements pyproject.toml parbaked dev
```

Open <http://localhost:8000/> and request access. Open the
[admin dashboard](http://localhost:8000/auth/admin) in a second tab, enter the
admin password printed in the server's startup output, and approve the request.
Then sign in on the app page. To create an event, leave the admin session signed in and open **Organize an event** on the app page.
This demo uses manual approval without a mail provider; approve only people you
know. Member sign-in lasts until the page is reloaded or closed.
Erasing an account via `DELETE /auth/me` removes its RSVPs from event totals.
The event form uses the admin cookie from the same origin. API clients can
create events with an admin Bearer token instead.

## Deploy to Fly.io

These steps require your own Fly.io account and `fly` CLI. Fly resources may
incur charges. From this directory, set `app` in `fly.toml` to a globally unique
name and change `primary_region` if desired. Use those same values below:

```sh
APP=your-unique-app-name
REGION=lhr
fly launch --no-deploy --copy-config
fly volumes list -a "$APP"
# Run only if launch did not already create a parbaked_data volume:
fly volumes create parbaked_data --region "$REGION" --size 1 -a "$APP"

# Save this value in your password manager for /auth/admin.
ADMIN_PASSWORD="$(openssl rand -hex 24)"
fly secrets set -a "$APP" \
  PARBAKED_APP_URL="https://$APP.fly.dev" \
  PARBAKED_JWT_SECRET="$(openssl rand -hex 32)" \
  PARBAKED_APPROVAL_TOKEN_SECRET="$(openssl rand -hex 32)" \
  PARBAKED_ADMIN_PASSWORD="$ADMIN_PASSWORD"

fly deploy --ha=false -a "$APP"
```

Open `https://<your-app>.fly.dev/` for the app and `/auth/admin` for approvals.
Keep the app on **one Machine** in the volume's region; its SQLite database
lives on the mounted `/data` volume.
