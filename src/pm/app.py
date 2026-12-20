"""ASGI application: JSON API, web UI and static files in one process."""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__, api, ui, ui_import, ui_items, ui_projects, ui_settings
from .errors import PMError
from .hardening import Hardening

app = FastAPI(title="PM app", version=__version__, docs_url="/api/docs", openapi_url="/api/openapi.json")
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "web" / "static")), name="static")
app.include_router(api.router)
app.include_router(ui_projects.router)  # before ui.router so /project/unsorted wins over /project/{slug}
app.include_router(ui_import.router)
app.include_router(ui_settings.router)
app.include_router(ui.router)  # before ui_items so POST /item/set is found before the item page's path pattern
app.include_router(ui_items.router)


def error_response(request: Request, exc: PMError):
    """The response for a PMError: the JSON envelope under /api/, the shared error page elsewhere."""
    if request.url.path.startswith("/api/"):
        return JSONResponse(exc.to_dict(), status_code=exc.http_status)
    html = ui.templates.get_template("error.html").render(
        request=request, error=exc, version=__version__, header=ui.build_header(api.store()), page="error")
    return HTMLResponse(html, status_code=exc.http_status)


@app.exception_handler(PMError)
async def pm_error(request: Request, exc: PMError):
    return error_response(request, exc)


async def refuse(scope, receive, exc: PMError):
    """Used by the hardening middleware, which runs before routing: build the same error response from a raw ASGI scope."""
    return error_response(Request(scope, receive), exc)


# The middleware wraps routing, so the checks run before any route reads a body or changes state.
app.add_middleware(Hardening, refuse=refuse)


def _shell_error(request: Request, status_code: int, message: str, hint: str | None = None):
    """Render the shared error page (header, nav and footer included) for a status code with no PMError."""
    err = PMError("NOT_FOUND" if status_code == 404 else "ERROR", message, hint)
    html = ui.templates.get_template("error.html").render(
        request=request, error=err, version=__version__, header=ui.build_header(api.store()), page="error")
    return HTMLResponse(html, status_code=status_code)


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    """HTML pages get the shell on 404 and 405; the JSON API keeps FastAPI's JSON body (handler design: dispatch on path)."""
    if request.url.path.startswith("/api/") or request.url.path.startswith("/static/"):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    if exc.status_code == 404:
        return _shell_error(request, 404, "There is no page at this address.", "Use the navigation above.")
    return _shell_error(request, exc.status_code, str(exc.detail))


@app.exception_handler(Exception)
async def unexpected_error(request: Request, exc: Exception):
    """Last-resort handler: an unexpected failure still renders the shell, without the exception text."""
    if request.url.path.startswith("/api/"):
        return JSONResponse({"ok": False, "error": {"code": "ERROR", "message": "Unexpected error."}}, status_code=500)
    return _shell_error(request, 500, "Something failed inside the app.", "The event log and the server log hold the detail.")
