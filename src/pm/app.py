"""ASGI application: JSON API, web UI and static files in one process."""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, api, ui
from .errors import PMError

app = FastAPI(title="PM app", version=__version__, docs_url="/api/docs", openapi_url="/api/openapi.json")
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "web" / "static")), name="static")
app.include_router(api.router)
app.include_router(ui.router)


@app.exception_handler(PMError)
async def pm_error(request: Request, exc: PMError):
    if request.url.path.startswith("/api/"):
        return JSONResponse(exc.to_dict(), status_code=exc.http_status)
    html = ui.templates.get_template("error.html").render(
        request=request, error=exc, version=__version__, status=api.store().status(), page="error")
    return HTMLResponse(html, status_code=exc.http_status)
