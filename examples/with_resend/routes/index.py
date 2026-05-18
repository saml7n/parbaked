"""Single greeting route — identical to `minimal/`.

The point of this example is the `parbaked.toml` next to it, not the
route code. The runtime sees `resend_key` (here, or via PARBAKED_RESEND_KEY
in the environment) and switches the email transport from ConsoleEmail
to ResendEmail without any code change.
"""

from fastapi import APIRouter, Depends

from parbaked import current_user

router = APIRouter()


@router.get("")
def hello(user=Depends(current_user)) -> dict:
    return {"hello": user.name}
