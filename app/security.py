"""Shared authentication for REST and every remote MCP transport."""
import hashlib
import secrets
from collections import OrderedDict
from threading import Lock
from time import monotonic

from fastapi import Request
from fastapi.responses import JSONResponse

from app.config import settings


class FailureWindow:
    """Bounded per-process throttle, keyed by the peer and never by a request header."""

    def __init__(self, limit: int):
        self.limit = limit
        self.failures: OrderedDict[str, list[float]] = OrderedDict()
        self.lock = Lock()

    def check(self, request: Request, *, failed: bool = False):
        peer = request.client.host if request.client else ""
        with self.lock:
            now = monotonic()
            recent = [t for t in self.failures.pop(peer, []) if t > now - 60]
            blocked = len(recent) >= self.limit
            if failed and not blocked:
                recent.append(now)
            if recent:
                self.failures[peer] = recent
            if len(self.failures) > 4096:
                self.failures.popitem(last=False)
        if blocked:
            return JSONResponse({"error": "Too many attempts"}, status_code=429,
                                headers={"Retry-After": "60", "Cache-Control": "no-store"})
        return None


login_failures = FailureWindow(10)
pair_failures = FailureWindow(5)


def configured_key() -> str:
    key = settings.API_KEY.strip()
    # Reject short/default credentials without retaining the old value in code.
    return key if len(key) >= 32 and len(set(key)) >= 12 else ""


def authenticated(headers) -> bool:
    key = configured_key()
    if not key:
        return False
    scheme, _, token = headers.get("authorization", "").partition(" ")
    provided = token.strip() if scheme.lower() == "bearer" else headers.get("x-api-key", "")
    return secrets.compare_digest(hashlib.sha256(provided.encode()).digest(),
                                  hashlib.sha256(key.encode()).digest())


async def verify_api_key(request: Request, call_next):
    """Default-deny HTTP gate, including mounted apps and future routes."""
    path = request.url.path
    public = (
        request.method in {"GET", "HEAD"}
        and (path in {"/", "/health", "/api/session/local-auth"} or path.startswith("/static/"))
    ) or (request.method == "POST" and path in {"/api/line/webhook", "/api/session/pair"})
    preflight = (
        request.method == "OPTIONS"
        and request.headers.get("origin")
        and request.headers.get("access-control-request-method")
    )
    if not public and not preflight:
        if not configured_key():
            return JSONResponse(
                status_code=503,
                content={"error": "Configure a strong API_KEY (32+ characters)"},
                headers={"Cache-Control": "no-store"},
            )
        # Refuse before checking the next guess, including a correct one.
        if limited := login_failures.check(request):
            return limited
        if not authenticated(request.headers):
            login_failures.check(request, failed=True)
            return JSONResponse(
                status_code=401, content={"error": "Unauthorized"},
                headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
            )
    pairing = path == "/api/session/pair" and request.method == "POST"
    if pairing and (limited := pair_failures.check(request)):
        return limited
    response = await call_next(request)
    if pairing and response.status_code in (400, 422):
        pair_failures.check(request, failed=True)
    if not public:
        response.headers["Cache-Control"] = "no-store"
    return response
