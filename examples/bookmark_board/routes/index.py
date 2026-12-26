from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse

router = APIRouter()
WEB = Path(__file__).resolve().parents[1] / "web"


@router.get("/", include_in_schema=False)
def home() -> FileResponse:
    return FileResponse(WEB / "index.html")


@router.get("/app.js", include_in_schema=False)
def script() -> FileResponse:
    return FileResponse(WEB / "app.js", media_type="text/javascript")
