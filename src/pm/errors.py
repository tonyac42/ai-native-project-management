"""Errors shared by the CLI, the API and the web UI, with stable codes and exit codes."""

from dataclasses import dataclass

# code -> (CLI exit code, HTTP status)
CODES = {
    "USAGE": (2, 400),
    "VALIDATION": (3, 422),
    "GATE_HUMAN_ONLY": (4, 403),
    "NOT_FOUND": (5, 404),
    "CONFLICT": (6, 409),
    "STORAGE_GUARD": (7, 503),
    "READ_ONLY": (8, 403),
    "FORBIDDEN": (4, 403),  # a request refused by the web hardening checks (cross-site, or not through the trusted proxy)
    "ERROR": (1, 500),
}


class PMError(Exception):
    """A failure the caller can act on: has a code, a message and an optional hint."""

    def __init__(self, code: str, message: str, hint: str | None = None, details=None):
        super().__init__(message)
        self.code = code if code in CODES else "ERROR"
        self.message = message
        self.hint = hint
        self.details = details

    @property
    def exit_code(self) -> int:
        return CODES[self.code][0]

    @property
    def http_status(self) -> int:
        return CODES[self.code][1]

    def to_dict(self) -> dict:
        err = {"code": self.code, "message": self.message}
        if self.hint:
            err["hint"] = self.hint
        if self.details is not None:
            err["details"] = self.details
        return {"ok": False, "error": err}


@dataclass(frozen=True)
class Actor:
    """Who is acting. Class 'human' passes gates; class 'agent' is refused at them."""

    name: str = "agent"
    cls: str = "agent"  # agent | human
    via: str = "cli"  # cli | api | web | file

    @property
    def is_human(self) -> bool:
        return self.cls == "human"

    def require_human(self, what: str, hint: str) -> None:
        if not self.is_human:
            raise PMError("GATE_HUMAN_ONLY", f"{what} is human-only.", hint)
