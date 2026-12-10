from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.models import DecideResponse, ErrorResponse, HealthResponse

logger = logging.getLogger("night_watch.api")

app = FastAPI(title="NIGHT WATCH", version="0.1.0")


class PipelineError(Exception):
    """Domain/protocol error raised by validation, sequencing, or pipeline stages."""

    def __init__(self, status_code: int, error_code: str) -> None:
        super().__init__(error_code)
        self.status_code = status_code
        self.error_code = error_code


def _error_response(status_code: int, code: str) -> JSONResponse:
    payload = ErrorResponse(error=code)  # type: ignore[arg-type]
    return JSONResponse(status_code=status_code, content=payload.model_dump())


@app.exception_handler(PipelineError)
async def handle_pipeline_error(_request: Request, exc: PipelineError) -> JSONResponse:
    return _error_response(exc.status_code, exc.error_code)


@app.exception_handler(RequestValidationError)
async def handle_validation_error(
    _request: Request, _exc: RequestValidationError
) -> JSONResponse:
    return _error_response(400, "MALFORMED_JSON")


@app.get("/health", response_model=HealthResponse, status_code=200)
async def health() -> dict[str, str]:
    """Return service readiness status."""
    return {"status": "ok"}


def _orchestrate_event(raw_event: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """
    Thin synchronous orchestrator connecting validation, session management,
    sequencing/idempotency, and the decision pipeline.

    Expected downstream functions (implemented by other specialist modules):
    - app.validation.validate_event(raw_event: dict[str, Any]) -> dict[str, Any]
    - app.sessions.get_or_init_session(event: dict[str, Any]) -> Any
    - app.sequencing.process_delivery(session: Any, event: dict[str, Any]) -> dict[str, Any]
    - app.pipeline.evaluate_event(session: Any, ordered_event: dict[str, Any]) -> tuple[int, dict[str, Any]]
    """
    try:
        from app.pipeline import evaluate_event
        from app.sequencing import process_delivery
        from app.sessions import get_or_init_session
        from app.validation import validate_event
    except ImportError as exc:
        logger.error("Downstream module import failed: %s", exc)
        raise PipelineError(500, "COMPILATION_FAILED") from exc

    validated_event = validate_event(raw_event)
    session = get_or_init_session(validated_event)
    delivery_result = process_delivery(session, validated_event)

    # If a duplicate seq or prior terminal outcome was already resolved, return it directly.
    if delivery_result.get("cached") and "outcome" in delivery_result:
        cached_outcome = delivery_result["outcome"]
        return int(cached_outcome["status_code"]), dict(cached_outcome["body"])

    ordered_event = delivery_result.get("event_to_process", validated_event)
    status_code, body = evaluate_event(session, ordered_event)

    if status_code == 200:
        validated_body = DecideResponse.model_validate(body).model_dump(exclude_none=True)
        return 200, validated_body

    return int(status_code), dict(body)


@app.post("/decide", status_code=200)
async def decide(request: Request) -> JSONResponse:
    """
    Accept one JSON event synchronously and return the decision or protocol error.
    """
    raw_bytes = await request.body()
    if not raw_bytes or not raw_bytes.strip():
        return _error_response(400, "MALFORMED_JSON")

    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _error_response(400, "MALFORMED_JSON")

    if not isinstance(parsed, dict):
        return _error_response(400, "MALFORMED_JSON")

    status_code, response_body = _orchestrate_event(parsed)
    return JSONResponse(status_code=status_code, content=response_body)