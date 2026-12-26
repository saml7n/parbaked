from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse

router = APIRouter()


@router.get("/", include_in_schema=False)
def home() -> FileResponse:
    return FileResponse(Path(__file__).resolve().parents[1] / "index.html")


@router.get("/app.js", include_in_schema=False)
def script() -> FileResponse:
    return FileResponse(
        Path(__file__).resolve().parents[1] / "app.js", media_type="text/javascript"
    )
