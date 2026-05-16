"""The smallest possible parbaked app.

Run:
    uv run uvicorn examples.minimal:app --reload

Then open http://localhost:8000/auth/signup.

On first run, parbaked auto-generates secrets and an admin password — both
printed in the startup banner. Use that password at /auth/admin to approve
yourself, then log in via /auth/login.
"""

from fastapi import FastAPI

from parbaked import Parbaked

app = FastAPI()
parbaked = Parbaked(app)
