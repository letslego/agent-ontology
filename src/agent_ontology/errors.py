"""One error type for everything an agent can get wrong.

Every rejection names what was wrong and, where possible, what is valid, so an
agent can correct its request in one more call instead of guessing.
"""

from __future__ import annotations


class OntologyError(Exception):
    def __init__(self, code: str, message: str, valid: list[str] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.valid = sorted(valid) if valid else []

    def to_dict(self) -> dict:
        out = {"code": self.code, "message": self.message}
        if self.valid:
            out["valid"] = self.valid
        return {"error": out}
