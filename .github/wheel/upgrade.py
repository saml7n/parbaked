"""Run one stage per interpreter against the same disposable per-user example."""

import json
import os
import sys
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path

from fastapi.testclient import TestClient
from sqlmodel import Session

import parbaked
from parbaked.auth.models import User, UserStatus
from parbaked.auth.passwords import hash_password
from parbaked.email import ConsoleEmail
from parbaked.runtime import create_app

stage, version = sys.argv[1:]
assert stage in {"seed", "upgrade", "restart"}
assert parbaked.__version__ == version and "site-packages" in Path(parbaked.__file__).parts
db = Path("example.db").resolve()
assert db.exists() == (stage != "seed")
app = create_app(
    database_url=f"sqlite:///{db}",
    admin_password="example-admin",
    secrets_file=Path(".parbaked.json"),
    email=ConsoleEmail(buffer=StringIO()),
)
account = {"email": "fixture@example.com", "password": "example-only-profile-4"}
if stage == "seed":
    with Session(app.state.parbaked.engine) as session:
        session.add(
            User(
                email=account["email"],
                name="Fixture",
                password_hash=hash_password(account["password"]),
                status=UserStatus.active,
                email_verified_at=datetime.now(UTC),
                approved_at=datetime.now(UTC),
            )
        )
        session.commit()

with TestClient(app) as client:
    assert client.get("/healthz").status_code == 200
    login = client.post("/auth/login", json=account)
    assert login.status_code == 200
    headers = {"Authorization": "Bearer " + login.json()["access_token"]}
    if stage != "seed":
        previous = client.get("/profile", headers=headers)
        assert previous.status_code == 200
        assert previous.json() == {
            "email": account["email"],
            "favourite_colour": "green",
            "bio": "seed" if stage == "upgrade" else "upgrade",
        }
    if stage != "restart":
        saved = client.post(
            "/profile", headers=headers, json={"bio": stage, "favourite_colour": "green"}
        )
        assert saved.status_code == 200 and saved.json()["ok"] is True
print("Per-user example", stage, version, "passed")

record = Path(os.environ["RUNNER_TEMP"]) / "example-upgrade.json"
stages = {} if stage == "seed" else json.loads(record.read_text())
stages[stage] = version
record.write_text(json.dumps(stages))
