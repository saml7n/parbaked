"""Using `parbaked.current_user` to protect your own FastAPI routes.

Run:
    uv run uvicorn examples.protected_routes:app --reload

Then sign up + approve yourself via /auth/admin. Log in via POST /auth/login —
the JSON response contains a `token` field. Use it as a Bearer token:

    curl http://localhost:8000/profile \\
        -H "Authorization: Bearer <token>"
"""

from fastapi import Depends, FastAPI

from parbaked import Parbaked
from parbaked.auth.models import User

app = FastAPI()
parbaked = Parbaked(app)


@app.get("/profile")
def profile(user: User = Depends(parbaked.current_user)) -> dict:
    """Anything depending on `parbaked.current_user` gets:

    - 401 if no Authorization header / bad token
    - 403 if the user isn't ``active`` (still pending, rejected, or unverified)
    - the User row otherwise
    """
    return {
        "id": str(user.id),
        "email": user.email,
        "name": user.name,
    }


@app.get("/")
def home() -> dict:
    return {"hello": "world (this route is public)"}
