"""Request correlation, JSON logs and a common error envelope."""

import json
import logging
import re
import sys
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from uuid import uuid4
from opentelemetry import trace

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException


request_id_context: ContextVar[str] = ContextVar("request_id", default="-")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        context = trace.get_current_span().get_span_context()
        entry = {
            "timestamp": utc_now(), "level": record.levelname,
            "service_name": record.name, "request_id": request_id_context.get(),
            "event": record.getMessage(), **getattr(record, "fields", {}),
            "trace_id": f"{context.trace_id:032x}" if context.is_valid else None,
            "span_id": f"{context.span_id:016x}" if context.is_valid else None,
        }
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)


def service_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, **details):
        self.status, self.code, self.message, self.details = status, code, message, details


def error_response(status: int, code: str, message: str, **details) -> JSONResponse:
    return JSONResponse(status_code=status, content={
        "error": {"code": code, "message": message, "request_id": request_id_context.get(), **details}
    })


def configure_http(app: FastAPI, service_name: str) -> logging.Logger:
    logger = service_logger(service_name)

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError):
        return error_response(exc.status, exc.code, exc.message, **exc.details)

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError):
        issues = [{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
        return error_response(422, "VALIDATION_ERROR", "请求参数不合法", issues=issues)

    @app.exception_handler(HTTPException)
    async def http_error_handler(request: Request, exc: HTTPException):
        return error_response(exc.status_code, "HTTP_ERROR", str(exc.detail))

    @app.middleware("http")
    async def correlate_and_log(request: Request, call_next):
        supplied = request.headers.get("X-Request-ID", "")
        rid = supplied if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", supplied) else uuid4().hex
        token = request_id_context.set(rid)
        trace.get_current_span().set_attribute("request.id", rid)
        started = time.perf_counter()
        logger.info("request_started", extra={"fields": {"method": request.method, "path": request.url.path}})
        try:
            try:
                response = await call_next(request)
            except Exception:
                logger.exception("internal_error")
                response = error_response(500, "INTERNAL_ERROR", "服务内部错误，请使用 request_id 查询日志")
            response.headers["X-Request-ID"] = rid
            logger.info("request_completed", extra={"fields": {
                "method": request.method, "path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            }})
            return response
        finally:
            request_id_context.reset(token)

    @app.get("/health")
    async def health():
        return {"status": "ok", "service_name": service_name}

    return logger
