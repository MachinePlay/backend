"""Every error response is an `ErrorOut`, whatever raised it."""

from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import Field
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.exceptions import AppException, InvalidError, NotFoundError
from app.schemas import ResponseModel


class ErrorBody(ResponseModel):
    code: str
    message: str
    # For `invalid_request`, each rejected field and why.
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorOut(ResponseModel):
    error: ErrorBody


def _response(
    status: int,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body = ErrorBody(code=code, message=message, details=details or {})
    return JSONResponse(ErrorOut(error=body).model_dump(), status, headers)


def _field(error: dict[str, Any]) -> str:
    # A JSON syntax error is located by its character offset.
    if error["type"] == "json_invalid":
        return "body"
    source, *path = error["loc"]
    return ".".join(map(str, path)) or str(source)


async def _on_app_exception(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, AppException)
    return _response(exc.status_code, exc.code, exc.message, exc.details)


async def _on_invalid_request(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    errors = exc.errors()
    # /game/not-a-uuid addresses nothing.
    if any(e["loc"][0] == "path" for e in errors):
        return await _on_app_exception(request, NotFoundError())

    details: dict[str, str] = {}
    messages: list[str] = []
    for e in errors:
        field, reason = _field(e), e["msg"]
        if e["type"] == "value_error":
            # Our own validators', which already name what they reject.
            reason = reason.removeprefix("Value error, ")
            messages.append(reason)
        else:
            messages.append(f"{field}: {reason}")
        details[field] = reason
    return await _on_app_exception(request, InvalidError("; ".join(messages), details))


async def _on_http_exception(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, HTTPException)
    code = HTTPStatus(exc.status_code).name.lower()
    headers = dict(exc.headers) if exc.headers else None
    return _response(exc.status_code, code, exc.detail, headers=headers)


class _UnhandledErrorMiddleware:
    """Answers 500 from inside CORSMiddleware: Starlette's own 500 has no CORS
    headers, so a browser reports it as an unreachable API."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def tracked_send(message: Message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, receive, tracked_send)
        except Exception:
            if not started:
                response = _response(500, "internal_error", "Internal server error")
                await response(scope, receive, send)
            # Uvicorn logs the traceback.
            raise


def install(app: FastAPI) -> None:
    """Call before adding CORSMiddleware, which has to wrap the 500s."""
    app.add_exception_handler(AppException, _on_app_exception)
    app.add_exception_handler(RequestValidationError, _on_invalid_request)
    app.add_exception_handler(HTTPException, _on_http_exception)
    app.add_middleware(_UnhandledErrorMiddleware)
