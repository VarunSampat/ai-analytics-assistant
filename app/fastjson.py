"""A JSON response that skips FastAPI's jsonable_encoder.

FastAPI walks every value of a returned dict through jsonable_encoder before
encoding it; on a 50,000-row answer that walk alone takes ~2.4 s. Answers are
plain dicts of strings and numbers, so the endpoints that return rows build
this response themselves and the body is one json.dumps call (~0.4 s).
"""
import json

from fastapi.responses import JSONResponse


class FastJSONResponse(JSONResponse):
    def render(self, content) -> bytes:
        return json.dumps(content, ensure_ascii=False, separators=(",", ":"),
                          default=str).encode("utf-8")
