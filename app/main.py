"""FastAPI application entrypoint for Night Watch."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.validation import ValidationError, parse_json_object, validate_event_shape

app = FastAPI(title="Night Watch", version="0.1.0")


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(
    _request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    """Return JSON errors instead of default HTML/plain responses."""
    status = exc.status_code if exc.status_code in (200, 400, 409, 422) else 400
    return JSONResponse(status_code=status, content={"error": "MALFORMED_JSON"})


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    _request: Request, _exc: RequestValidationError
) -> JSONResponse:
    """Return 400 JSON if FastAPI validation ever triggers."""
    return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})


@app.exception_handler(Exception)
async def unhandled_exception_handler(
    _request: Request, _exc: Exception
) -> JSONResponse:
    """Guarantee POST /decide never returns a 500."""
    return JSONResponse(status_code=400, content={"error": "INVALID_FIELD"})


@app.get("/health")
async def health() -> JSONResponse:
    """Liveness/readiness endpoint."""
    return JSONResponse(status_code=200, content={"status": "ok"})


@app.post("/decide")
async def decide(request: Request) -> JSONResponse:
    """Process a single Night Watch event."""
    raw_body = await request.body()
    try:
        event = parse_json_object(raw_body)
        validate_event_shape(event)
    except ValidationError as exc:
        return JSONResponse(status_code=exc.status, content={"error": exc.code})

    return JSONResponse(
        status_code=200,
        content={
            "decision": "ACK",
            "reason_codes": ["NONE"],
            "matched_rules": [],
            "actions": [],
        },
    )
