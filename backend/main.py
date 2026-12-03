"""FastAPI backend for the dual-engine OCR web app — with MySQL persistence."""

import os
import io
import re
import json
import urllib.parse
import hmac
import secrets
import time
import unicodedata
import uuid
import shutil
import logging
import asyncio
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import date as _date, timedelta as _timedelta
from pathlib import Path
from typing import Optional

os.environ.setdefault("PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION", "python")

try:
    from dotenv import load_dotenv
    _env_file = Path(__file__).resolve().parent.parent / ".env"
    if _env_file.exists():
        load_dotenv(_env_file)
except ImportError:
    pass

from pydantic import BaseModel, Field, constr
from fastapi import FastAPI, File, Form, UploadFile, HTTPException, BackgroundTasks, Query, Depends, Path as FPath, Body
from fastapi.responses import JSONResponse, FileResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from fastapi import Request
from fastapi.middleware.cors import CORSMiddleware
import aiofiles
import zipfile
import csv

from backend import database as db

# ---------------------------------------------------------------------------
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

BASE_DIR    = Path(__file__).resolve().parent.parent
UPLOAD_DIR  = BASE_DIR / "uploads"
RESULT_DIR  = BASE_DIR / "results"
UPLOAD_DIR.mkdir(exist_ok=True)
RESULT_DIR.mkdir(exist_ok=True)

ALLOWED_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp",
    ".pdf",
    ".xlsx", ".xls", ".xlsm",
}
MAX_FILE_SIZE_MB = 50
MAX_QUEUED_JOBS = int(os.getenv("MAX_QUEUED_JOBS", "20"))
ENVIRONMENT  = os.getenv("ENVIRONMENT", "development").strip().lower()
IS_PRODUCTION = ENVIRONMENT == "production"
# Auth is always enforced on protected routes. REQUIRE_AUTH is retained as an
# explicit operator switch: production forces it on (fail-closed).
_require_auth_env = os.getenv("REQUIRE_AUTH", "false").strip().lower() in ("true", "1", "yes")
REQUIRE_AUTH = True if IS_PRODUCTION else _require_auth_env
OCR_API_KEY  = os.getenv("OCR_API_KEY", "").strip()

_raw_proxies = os.getenv("TRUSTED_PROXIES", "").strip()
TRUSTED_PROXIES = {p.strip() for p in _raw_proxies.split(",") if p.strip()}

JOB_ID_REGEX = r"^[a-zA-Z0-9_\-]+$"

_default_origins = "http://localhost:8080,http://127.0.0.1:8080"
_raw_origins = os.getenv("CORS_ORIGINS", _default_origins).strip()
if _raw_origins == "*":
    CORS_ORIGINS = ["*"]
else:
    CORS_ORIGINS = [o.strip() for o in _raw_origins.split(",") if o.strip()]

_WEAK_DB_PASSWORDS = frozenset({"", "ocrpassword", "rootpassword", "password", "changeme"})


def validate_runtime_config() -> None:
    """Fail-closed production checks. Safe to call from startup and tests."""
    if not IS_PRODUCTION:
        return
    if CORS_ORIGINS == ["*"] or "*" in CORS_ORIGINS:
        raise db.ConfigurationError(
            "CORS_ORIGINS=* is forbidden when ENVIRONMENT=production. "
            "Set explicit origin URLs (comma-separated)."
        )
    if not REQUIRE_AUTH:
        raise db.ConfigurationError(
            "REQUIRE_AUTH cannot be disabled when ENVIRONMENT=production."
        )
    mysql_password = os.getenv("MYSQL_PASSWORD", "").strip()
    if mysql_password in _WEAK_DB_PASSWORDS:
        raise db.ConfigurationError(
            "MYSQL_PASSWORD must be set to a strong unique value in production "
            "(weak/default passwords are rejected)."
        )
    admin_password = os.getenv("ADMIN_PASSWORD", "").strip()
    # ADMIN_PASSWORD is mandatory whenever production boots with an empty users
    # table (enforced in db._seed_default_admin). Warn early if unset so ops
    # notice before first-boot seed runs.
    if not admin_password:
        logger.warning(
            "ADMIN_PASSWORD is unset while ENVIRONMENT=production — startup will "
            "fail if the users table is empty (first boot)."
        )
    elif admin_password == db._INSECURE_DEFAULT_ADMIN_PASSWORD:
        raise db.ConfigurationError(
            "ADMIN_PASSWORD must not use the known insecure default in production."
        )


# Validate as early as possible so misconfigured prod never serves traffic.
# Non-production environments skip these checks (local/dev DX preserved).
try:
    validate_runtime_config()
except db.ConfigurationError as _cfg_exc:
    logger.error("Fatal configuration error: %s", _cfg_exc)
    raise SystemExit(f"Fatal configuration error: {_cfg_exc}") from _cfg_exc

app = FastAPI(
    title="Dual-Engine OCR API",
    description="PaddleOCR + Docling + DeepSeek-OCR unified OCR system with MySQL persistence",
    version="2.0.0",
    docs_url=None if IS_PRODUCTION else "/docs",
    redoc_url=None if IS_PRODUCTION else "/redoc",
    openapi_url=None if IS_PRODUCTION else "/openapi.json",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-API-Key"],
)


def _parse_origin_list(raw: str) -> list[str]:
    text = (raw or "").strip()
    if not text:
        return []
    if text == "*":
        return ["*"]
    return [o.strip() for o in text.split(",") if o.strip()]


def _share_cors_allows(origin: str) -> bool:
    """Whether an Origin may call /api/share/* (from order_share_cors_origins)."""
    if not origin:
        return False
    allowed = _parse_origin_list(db.get_setting("order_share_cors_origins", "*"))
    if not allowed:
        return False
    if "*" in allowed:
        return True
    return origin in allowed


@app.middleware("http")
async def share_api_cors(request: Request, call_next):
    """CORS for scoped order-items share API (readable by other web apps)."""
    path = request.url.path or ""
    if not path.startswith("/api/share/"):
        return await call_next(request)

    origin = request.headers.get("origin", "").strip()
    if request.method == "OPTIONS":
        if origin and _share_cors_allows(origin):
            headers = {
                "Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, Authorization, X-API-Key",
                "Access-Control-Max-Age": "86400",
                "Vary": "Origin",
            }
            return Response(status_code=204, headers=headers)
        return Response(status_code=403)

    response = await call_next(request)
    if origin and _share_cors_allows(origin):
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-API-Key"
        response.headers["Vary"] = "Origin"
    return response


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-XSS-Protection", "1; mode=block")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if _is_https_request(request):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: blob:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'",
    )
    return response


# ---------------------------------------------------------------------------
# Security helpers: Auth, Rate Limiting, Magic-Byte Validation, Audit Log
# ---------------------------------------------------------------------------
_rate_buckets: dict[str, deque] = defaultdict(deque)
_last_rate_cleanup: float = 0.0


def _cleanup_rate_buckets(now: float) -> None:
    """Evict expired rate-limit bucket entries to prevent memory growth over time."""
    global _last_rate_cleanup
    if now - _last_rate_cleanup < 60.0 and len(_rate_buckets) < 1000:
        return
    _last_rate_cleanup = now
    stale_keys = [k for k, dq in _rate_buckets.items() if not dq or now - dq[-1] > 300]
    for k in stale_keys:
        _rate_buckets.pop(k, None)
    if len(_rate_buckets) > 5000:
        excess = len(_rate_buckets) - 5000
        for k in list(_rate_buckets.keys())[:excess]:
            _rate_buckets.pop(k, None)


def _client_ip(request: Request) -> str:
    """Resolve client IP, honoring X-Forwarded-For only when behind a trusted proxy."""
    remote_host = request.client.host if request.client else "unknown"
    if remote_host in TRUSTED_PROXIES or "all" in TRUSTED_PROXIES:
        xff = request.headers.get("X-Forwarded-For")
        if xff:
            return xff.split(",")[0].strip()
        x_real_ip = request.headers.get("X-Real-IP")
        if x_real_ip:
            return x_real_ip.strip()
    return remote_host


def _audit(request: Request, action: str, detail: str = "") -> None:
    logger.info("AUDIT ip=%s action=%s %s", _client_ip(request), action, detail)


SESSION_COOKIE_NAME = "ocr_session"
SESSION_TTL_SECONDS = int(os.getenv("SESSION_TTL_SECONDS", "43200"))


def _is_https_request(request: Request) -> bool:
    """Detect HTTPS for Secure cookies / HSTS.

    Direct TLS (`request.url.scheme == https`) always counts. `X-Forwarded-Proto`
    is honored only when the peer is in TRUSTED_PROXIES (or TRUSTED_PROXIES=all),
    so clients cannot spoof Secure cookies over plain HTTP. Local HTTP is
    unchanged — cookies are issued without the Secure flag.
    """
    if request.url.scheme == "https":
        return True
    remote_host = request.client.host if request.client else ""
    if remote_host in TRUSTED_PROXIES or "all" in TRUSTED_PROXIES:
        xfp = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        return xfp == "https"
    return False


def _get_authenticated_user(request: Request) -> Optional[dict]:
    """
    Resolve the authenticated user from:
      1. Server-side HttpOnly session cookie (`ocr_session`) verified against `ocr_sessions`, OR
      2. Configured `OCR_API_KEY` via `X-API-Key` / `Authorization: Bearer` header.
    Returns None if unauthenticated. Never fails open.
    """
    raw_token = ""
    if hasattr(request, "cookies") and hasattr(request.cookies, "get"):
        val = request.cookies.get(SESSION_COOKIE_NAME, "")
        if isinstance(val, str):
            raw_token = val.strip()
    if raw_token:
        user = db.get_session_user(raw_token)
        if user:
            return user

    active_api_key = (OCR_API_KEY or db.get_setting("ocr_api_key", "").strip()).strip()
    if active_api_key:
        key = request.headers.get("X-API-Key", "")
        if not key:
            auth = request.headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                key = auth[7:].strip()
        if key and hmac.compare_digest(key, active_api_key):
            return {"id": 0, "username": "api-key", "display_name": "API Key", "role": "admin"}

    return None


def _require_api_key(request: Request) -> dict:
    """Strictly require an authenticated session (or configured API key) on all protected routes."""
    user = _get_authenticated_user(request)
    if not user:
        logger.warning("AUDIT ip=%s action=auth_required path=%s", _client_ip(request), request.url.path)
        raise HTTPException(status_code=401, detail="Authentication required")
    request.state.user = user
    return user


def _require_admin(request: Request) -> dict:
    """Strictly require an authenticated admin user."""
    user = _require_api_key(request)
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin privileges required")
    return user


def _extract_bearer_or_api_key(request: Request) -> str:
    key = request.headers.get("X-API-Key", "").strip()
    if key:
        return key
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _require_order_share_key(request: Request) -> dict:
    """
    Auth for /api/share/* — dedicated order_share_api_key only (read-only scope).
    Does not accept session cookies or the full OCR admin API key.
    """
    if db.get_setting("order_share_enabled", "0").strip() not in ("1", "true", "yes", "on"):
        raise HTTPException(status_code=403, detail="Order share API is disabled")
    configured = db.get_setting("order_share_api_key", "").strip()
    if not configured:
        raise HTTPException(status_code=403, detail="Order share API key is not configured")
    provided = _extract_bearer_or_api_key(request)
    if not provided or not hmac.compare_digest(provided, configured):
        _audit(request, "share_auth_failed", f"path={request.url.path}")
        raise HTTPException(status_code=401, detail="Invalid or missing share API key")
    return {"id": 0, "username": "order-share", "display_name": "Order Share API", "role": "share"}


def _order_share_allowed_codes() -> set[str] | None:
    """
    Return allowed client codes for share API.
    None means all (*) ; empty set means none configured.
    """
    raw = db.get_setting("order_share_clients", "*").strip()
    if not raw or raw == "*":
        return None
    codes = {c.strip().lower() for c in raw.split(",") if c.strip()}
    return codes


def _assert_client_shareable(client_code: str) -> str:
    from backend.order_items import safe_client_code
    code = safe_client_code(client_code)
    allowed = _order_share_allowed_codes()
    if allowed is not None and code.lower() not in allowed and code not in allowed:
        raise HTTPException(status_code=403, detail=f"Client '{code}' is not enabled for sharing")
    return code


def _setting_flag_on(key: str, default: str = "0") -> bool:
    return db.get_setting(key, default).strip().lower() in ("1", "true", "yes", "on")


def _require_order_share_op(op: str) -> None:
    """Enforce per-op CRUD toggles for the share API (read/create/update/delete)."""
    key = {
        "read": "order_share_allow_read",
        "create": "order_share_allow_create",
        "update": "order_share_allow_update",
        "delete": "order_share_allow_delete",
    }.get(op)
    if not key:
        raise HTTPException(status_code=500, detail="Unknown share operation")
    default = "1" if op == "read" else "0"
    if not _setting_flag_on(key, default):
        raise HTTPException(status_code=403, detail=f"Share API {op.upper()} is disabled")


def _iter_shareable_clients() -> list[dict]:
    clients = db.list_clients(with_counts=False) or []
    allowed = _order_share_allowed_codes()
    out = []
    for c in clients:
        code = (c.get("code") or "").strip()
        if not code:
            continue
        if allowed is not None and code.lower() not in allowed and code not in allowed:
            continue
        out.append(c)
    return out


def _check_rate_limit(request: Request, bucket: str, max_requests: int, window_s: int = 60) -> None:
    now = time.monotonic()
    _cleanup_rate_buckets(now)
    key = f"{bucket}:{_client_ip(request)}"
    dq = _rate_buckets[key]
    while dq and now - dq[0] > window_s:
        dq.popleft()
    if len(dq) >= max_requests:
        logger.warning("AUDIT ip=%s action=rate_limited bucket=%s", _client_ip(request), bucket)
        raise HTTPException(status_code=429, detail="Too many requests, please try again later")
    dq.append(now)


def _verify_magic_bytes(path: Path, ext: str) -> bool:
    """Verify file header magic bytes match the declared extension."""
    try:
        with open(path, "rb") as fh:
            hdr = fh.read(16)
    except OSError:
        return False
    if ext == ".pdf":
        return hdr.startswith(b"%PDF-")
    if ext == ".png":
        return hdr.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in (".jpg", ".jpeg"):
        return hdr.startswith(b"\xff\xd8\xff")
    if ext == ".webp":
        return len(hdr) >= 12 and hdr[:4] == b"RIFF" and hdr[8:12] == b"WEBP"
    if ext in (".xlsx", ".xlsm"):
        if not hdr.startswith((b"PK\x03\x04", b"PK\x05\x06")):
            return False
        try:
            with zipfile.ZipFile(path, "r") as zf:
                names = zf.namelist()
                return "[Content_Types].xml" in names or any(n.startswith("xl/") for n in names)
        except Exception:
            return False
    if ext == ".xls":
        return hdr.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
    return False

# Static + templates (static assets are served through an auth-gated route below)
FRONTEND_DIR = BASE_DIR / "frontend"
STATIC_DIR   = (FRONTEND_DIR / "static").resolve()
templates    = Jinja2Templates(directory=str(FRONTEND_DIR / "templates"))
_PUBLIC_STATIC_FILES = {"login.css", "login.js"}

# In-memory job registry {job_id: status_dict}  (always populated, DB is secondary store)
jobs: dict[str, dict] = {}
MAX_IN_MEMORY_JOBS = 200
VALID_ENGINES = {"all", "both", "paddle", "docling", "deepseek"}

# Serialize OCR inference to a single worker thread — PaddlePaddle's C++ predictor
# is not thread-safe under concurrent calls and running multiple pipelines risks OOM.
_ocr_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ocr-worker")


def _prune_jobs():
    """Evict oldest finished jobs when the in-memory registry exceeds MAX_IN_MEMORY_JOBS."""
    if len(jobs) <= MAX_IN_MEMORY_JOBS:
        return
    finished = [jid for jid, j in jobs.items() if j.get("status") in ("done", "error")]
    for jid in finished[: len(jobs) - MAX_IN_MEMORY_JOBS]:
        jobs.pop(jid, None)


# ---------------------------------------------------------------------------
# Startup: initialise MySQL
# ---------------------------------------------------------------------------

@app.on_event("startup")
async def on_startup():
    # Re-check in case env was mutated after import (tests); production stays fail-closed.
    validate_runtime_config()
    if IS_PRODUCTION and not REQUIRE_AUTH:
        raise db.ConfigurationError(
            "REQUIRE_AUTH cannot be disabled when ENVIRONMENT=production."
        )

    loop = asyncio.get_event_loop()
    try:
        connected = await loop.run_in_executor(None, db.init_db)
    except db.ConfigurationError as exc:
        logger.error("Fatal configuration error during DB init: %s", exc)
        raise SystemExit(f"Fatal configuration error: {exc}") from exc

    if connected:
        logger.info(
            "MySQL persistence enabled (ocrdatabasedb) — session authentication active "
            "(environment=%s require_auth=%s)",
            ENVIRONMENT,
            REQUIRE_AUTH,
        )
        stale = await loop.run_in_executor(None, db.cleanup_stale_jobs, 5)
        if stale:
            logger.info("Marked %d orphaned job(s) as error", stale)
    else:
        if IS_PRODUCTION:
            raise SystemExit(
                "Database connection is required when ENVIRONMENT=production — "
                "refusing to start without MySQL/MariaDB."
            )
        logger.warning("MySQL unavailable — authentication and persistence require DB connection")


# ---------------------------------------------------------------------------
# Auth & UI Entry Routes
# ---------------------------------------------------------------------------

class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=256)
    new_password:     str = Field(..., min_length=8, max_length=256)


class CreateUserRequest(BaseModel):
    username:     str = Field(..., min_length=3, max_length=64)
    password:     str = Field(..., min_length=8, max_length=256)
    display_name: str = Field(default="", max_length=128)
    role:         str = Field(default="user", max_length=16)


@app.get("/login")
async def login_page(request: Request):
    if _get_authenticated_user(request):
        return RedirectResponse(url="/", status_code=302, headers={"Cache-Control": "no-store"})
    return FileResponse(str(FRONTEND_DIR / "templates" / "login.html"), headers={"Cache-Control": "no-store"})


@app.get("/")
async def index(request: Request):
    if not _get_authenticated_user(request):
        return RedirectResponse(url="/login", status_code=302, headers={"Cache-Control": "no-store"})
    return FileResponse(str(FRONTEND_DIR / "templates" / "index.html"), headers={"Cache-Control": "no-store"})


@app.get("/static/{file_path:path}")
async def serve_static(request: Request, file_path: str):
    """Serve static assets; only login.css and login.js are accessible before login."""
    clean_rel = file_path.lstrip("/")
    if clean_rel not in _PUBLIC_STATIC_FILES:
        _require_api_key(request)
    target = (STATIC_DIR / clean_rel).resolve()
    if not target.is_relative_to(STATIC_DIR) or not target.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(str(target))


@app.post("/api/auth/login")
async def auth_login(request: Request, payload: LoginRequest):
    """Authenticate user credentials, enforce lockout/rate-limit, and set HttpOnly session cookie."""
    login_rpm = db.get_setting_int("login_rate_limit_per_min", 20, min_val=1, max_val=600)
    _check_rate_limit(request, "login", max_requests=login_rpm, window_s=60)

    user, status = db.authenticate_user(payload.username, payload.password)
    if status == "unavailable":
        raise HTTPException(status_code=503, detail="Database unavailable — cannot verify credentials")
    if status == "locked":
        _audit(request, "login_locked", f"username={payload.username}")
        lockout_mins = db.get_setting_int("login_lockout_minutes", 15, min_val=1, max_val=1440)
        raise HTTPException(status_code=429, detail=f"ログイン試行回数が上限を超えました。{lockout_mins}分後に再試行してください。")
    if status == "inactive":
        _audit(request, "login_inactive", f"username={payload.username}")
        raise HTTPException(status_code=403, detail="このアカウントは無効化されています。")
    if status != "ok" or not user:
        _audit(request, "login_failed", f"username={payload.username}")
        raise HTTPException(status_code=401, detail="ユーザー名またはパスワードが正しくありません。")

    # Session fixation defense: revoke any prior token before issuing a new one
    old_token = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
    if old_token:
        db.delete_session(old_token)

    ttl_seconds = db.get_setting_int("session_ttl_seconds", SESSION_TTL_SECONDS, min_val=300, max_val=2592000)
    raw_token = db.create_session(
        user_id=user["id"],
        ip_address=_client_ip(request),
        user_agent=request.headers.get("User-Agent", ""),
        ttl_seconds=ttl_seconds,
    )
    _audit(request, "login_success", f"username={user['username']} role={user['role']}")

    resp = JSONResponse({"status": "ok", "user": user})
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_token,
        max_age=ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
        path="/",
    )
    return resp


@app.post("/api/auth/logout")
async def auth_logout(request: Request):
    """Revoke active server-side session and clear cookie."""
    raw_token = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
    if raw_token:
        db.delete_session(raw_token)
    _audit(request, "logout")
    resp = JSONResponse({"status": "ok"})
    resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/", samesite="lax")
    return resp


@app.get("/api/auth/me")
async def auth_me(user: dict = Depends(_require_api_key)):
    return {"user": user}


@app.post("/api/auth/change-password")
async def auth_change_password(
    request: Request,
    payload: ChangePasswordRequest,
    user: dict = Depends(_require_api_key),
):
    if not user.get("id"):
        raise HTTPException(status_code=400, detail="API-key users cannot change password here")
    cur_token = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
    ok, msg = db.change_user_password(
        user_id=user["id"],
        current_password=payload.current_password,
        new_password=payload.new_password,
        current_token=cur_token,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    _audit(request, "password_changed", f"username={user['username']}")
    return {"status": "ok", "message": msg}


@app.get("/api/auth/users")
async def auth_list_users(admin: dict = Depends(_require_admin)):
    users = db.list_users()
    for u in users:
        for k in ("last_login_at", "created_at"):
            if u.get(k) is not None:
                u[k] = str(u[k])
    return users


@app.post("/api/auth/users", status_code=201)
async def auth_create_user(request: Request, payload: CreateUserRequest, admin: dict = Depends(_require_admin)):
    try:
        created = db.create_user(
            username=payload.username,
            password=payload.password,
            display_name=payload.display_name,
            role=payload.role,
        )
        _audit(request, "user_created", f"by={admin['username']} target={created['username']}")
        return created
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as exc:
        if "Duplicate entry" in str(exc):
            raise HTTPException(status_code=409, detail="このユーザー名は既に登録されています")
        raise HTTPException(status_code=500, detail="ユーザー作成に失敗しました")


@app.delete("/api/auth/users/{user_id}")
async def auth_delete_user(request: Request, user_id: int, admin: dict = Depends(_require_admin)):
    if user_id == admin.get("id"):
        raise HTTPException(status_code=400, detail="自分自身のアカウントは削除できません")
    if not db.delete_user(user_id):
        raise HTTPException(status_code=404, detail="User not found")
    _audit(request, "user_deleted", f"by={admin['username']} target_id={user_id}")
    return {"deleted": True, "id": user_id}


class SettingsUpdateRequest(BaseModel):
    settings: dict


@app.get("/api/settings")
async def get_system_settings(admin: dict = Depends(_require_admin)):
    """Return all dynamic runtime settings stored in MySQL (secrets masked)."""
    return {"settings": db.get_all_settings(mask_secrets=True)}


@app.put("/api/settings")
async def update_system_settings(
    request: Request,
    payload: SettingsUpdateRequest,
    admin: dict = Depends(_require_admin),
):
    """Update dynamic runtime settings in MySQL."""
    try:
        updated = db.update_settings(payload.settings, updated_by=admin.get("username", "admin"))
        _audit(request, "settings_updated", f"by={admin['username']} keys={','.join(sorted(payload.settings.keys()))}")
        return {"status": "ok", "settings": updated}
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as exc:
        logger.error("Failed to update settings: %s", exc)
        raise HTTPException(status_code=500, detail="設定の保存に失敗しました")


@app.post("/api/settings/order-share/generate-key")
async def generate_order_share_key(request: Request, admin: dict = Depends(_require_admin)):
    """Generate and persist a new dedicated order-share API key."""
    new_key = secrets.token_urlsafe(32)
    try:
        db.ensure_default_settings()
        db.update_settings(
            {
                "order_share_api_key": new_key,
                "order_share_enabled": "1",
            },
            updated_by=admin.get("username", "admin"),
        )
    except Exception as exc:
        logger.error("Failed to generate share key: %s", exc)
        raise HTTPException(status_code=500, detail="共有キーの生成に失敗しました") from exc
    _audit(request, "order_share_key_generated", f"by={admin['username']}")
    return {
        "status": "ok",
        "api_key": new_key,
        "enabled": True,
        "message": "新しい共有APIキーを生成しました。この値は再表示できません。",
    }


@app.get("/api/share/v1/clients", dependencies=[Depends(_require_order_share_key)])
async def share_list_clients(request: Request):
    """List client codes whose order_items_* tables are shareable."""
    _require_order_share_op("read")
    _check_rate_limit(request, "share_read", max_requests=120, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    out = []
    for c in _iter_shareable_clients():
        code = (c.get("code") or "").strip()
        out.append({
            "code": code,
            "name_ja": c.get("name_ja") or "",
            "name_en": c.get("name_en") or "",
            "table": f"order_items_{code}",
            "endpoint": f"/api/share/v1/order-items/{code}",
        })
    return {
        "clients": out,
        "count": len(out),
        "crud": {
            "read": _setting_flag_on("order_share_allow_read", "1"),
            "create": _setting_flag_on("order_share_allow_create", "0"),
            "update": _setting_flag_on("order_share_allow_update", "0"),
            "delete": _setting_flag_on("order_share_allow_delete", "0"),
        },
    }


@app.get("/api/share/v1/order-items", dependencies=[Depends(_require_order_share_key)])
async def share_list_all_order_items(
    request: Request,
    status: str = Query(default="all", pattern="^(pending|sent|all)$"),
    limit_per_client: int = Query(default=500, ge=1, le=2000),
):
    """Return order_items data for every share-enabled client."""
    _require_order_share_op("read")
    _check_rate_limit(request, "share_read", max_requests=60, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    clients_out = []
    total = 0
    for c in _iter_shareable_clients():
        code = (c.get("code") or "").strip()
        payload = db.list_order_items(client_code=code, status=status, limit=limit_per_client)
        items = payload.get("items") or []
        total += len(items)
        clients_out.append({
            "table": f"order_items_{code}",
            "client_code": payload.get("client_code") or code,
            "name_ja": c.get("name_ja") or "",
            "name_en": c.get("name_en") or "",
            "columns": payload.get("columns") or [],
            "items": items,
            "count": len(items),
        })
    _audit(request, "share_order_items_all", f"clients={len(clients_out)} items={total} status={status}")
    return {
        "clients": clients_out,
        "client_count": len(clients_out),
        "total_items": total,
        "status_filter": status,
        "limit_per_client": limit_per_client,
    }


@app.get("/api/share/v1/order-items/{client_code}", dependencies=[Depends(_require_order_share_key)])
async def share_list_order_items(
    request: Request,
    client_code: str = FPath(..., min_length=1, max_length=64),
    status: str = Query(default="all", pattern="^(pending|sent|all)$"),
    limit: int = Query(default=500, ge=1, le=2000),
):
    """
    Share order_items_<client_code> rows with external web apps.
    Auth: X-API-Key / Bearer = order_share_api_key (settings).
    """
    _require_order_share_op("read")
    _check_rate_limit(request, "share_read", max_requests=120, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    code = _assert_client_shareable(client_code)
    try:
        payload = db.list_order_items(client_code=code, status=status, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _audit(request, "share_order_items", f"client={code} status={status} n={len(payload.get('items') or [])}")
    return {
        "table": f"order_items_{code}",
        "client_code": payload.get("client_code") or code,
        "columns": payload.get("columns") or [],
        "items": payload.get("items") or [],
        "count": len(payload.get("items") or []),
        "status_filter": status,
    }


@app.post("/api/share/v1/order-items/{client_code}", dependencies=[Depends(_require_order_share_key)])
async def share_create_order_item(
    request: Request,
    client_code: str = FPath(..., min_length=1, max_length=64),
    body: dict = Body(default_factory=dict),
):
    """Create one row in order_items_<client_code> (requires Create enabled)."""
    _require_order_share_op("create")
    _check_rate_limit(request, "share_write", max_requests=60, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    code = _assert_client_shareable(client_code)
    try:
        result = db.share_create_order_item(code, body or {})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _audit(request, "share_order_item_create", f"client={code} id={(result.get('item') or {}).get('id')}")
    return result


@app.put("/api/share/v1/order-items/{client_code}/{item_id}", dependencies=[Depends(_require_order_share_key)])
async def share_update_order_item(
    request: Request,
    client_code: str = FPath(..., min_length=1, max_length=64),
    item_id: int = FPath(..., ge=1),
    body: dict = Body(default_factory=dict),
):
    """Update one row by id (requires Update enabled)."""
    _require_order_share_op("update")
    _check_rate_limit(request, "share_write", max_requests=60, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    code = _assert_client_shareable(client_code)
    try:
        result = db.share_update_order_item(code, item_id, body or {})
    except ValueError as exc:
        msg = str(exc)
        status = 404 if "not found" in msg.lower() else 400
        raise HTTPException(status_code=status, detail=msg)
    _audit(request, "share_order_item_update", f"client={code} id={item_id}")
    return result


@app.delete("/api/share/v1/order-items/{client_code}/{item_id}", dependencies=[Depends(_require_order_share_key)])
async def share_delete_order_item(
    request: Request,
    client_code: str = FPath(..., min_length=1, max_length=64),
    item_id: int = FPath(..., ge=1),
):
    """Delete one row by id (requires Delete enabled)."""
    _require_order_share_op("delete")
    _check_rate_limit(request, "share_write", max_requests=60, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    code = _assert_client_shareable(client_code)
    try:
        result = db.share_delete_order_item(code, item_id)
    except ValueError as exc:
        msg = str(exc)
        status = 404 if "not found" in msg.lower() else 400
        raise HTTPException(status_code=status, detail=msg)
    _audit(request, "share_order_item_delete", f"client={code} id={item_id}")
    return result


@app.post("/api/ocr/upload", dependencies=[Depends(_require_api_key)])
async def upload_and_ocr(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    engine: str = "all",   # "all" | "paddle" | "docling" | "deepseek" | "both"
    client_id: Optional[int] = Query(default=None),
    form_client_id: Optional[str] = Form(default=None, alias="client_id"),
):
    """Upload a file and start OCR processing. Returns a job_id for polling."""
    _check_rate_limit(request, "upload", max_requests=20, window_s=60)

    max_queued = db.get_setting_int("max_queued_jobs", MAX_QUEUED_JOBS, min_val=1, max_val=200)
    active_jobs = sum(1 for j in jobs.values() if j.get("status") in ("queued", "processing"))
    if active_jobs >= max_queued:
        raise HTTPException(status_code=503, detail="OCR queue is full, please retry shortly")

    safe_name = Path(file.filename or "upload").name
    ext = Path(safe_name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        _audit(request, "upload_rejected", f"reason=bad_ext ext={ext}")
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '{ext}'. Allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))}",
        )
    if engine not in VALID_ENGINES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported engine '{engine}'. Allowed: {', '.join(sorted(VALID_ENGINES))}",
        )

    selected_client_id: Optional[int] = client_id
    if selected_client_id is None and form_client_id is not None and str(form_client_id).strip():
        try:
            parsed_cid = int(str(form_client_id).strip())
            if parsed_cid > 0:
                selected_client_id = parsed_cid
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid client_id")

    # 取引先 must be chosen explicitly before OCR (no auto-only upload).
    if selected_client_id is None or selected_client_id <= 0:
        _audit(request, "upload_rejected", "reason=missing_client_id")
        raise HTTPException(
            status_code=400,
            detail="取引先 (Client) の選択は必須です / client_id is required",
        )

    job_id = str(uuid.uuid4())
    dest = UPLOAD_DIR / f"{job_id}{ext}"

    max_file_mb = db.get_setting_int("max_file_size_mb", MAX_FILE_SIZE_MB, min_val=1, max_val=500)
    # Stream upload to disk
    async with aiofiles.open(dest, "wb") as f:
        total = 0
        while chunk := await file.read(1024 * 256):
            total += len(chunk)
            if total > max_file_mb * 1024 * 1024:
                dest.unlink(missing_ok=True)
                raise HTTPException(status_code=413, detail=f"File too large (max {max_file_mb} MB)")
            await f.write(chunk)

    if total == 0 or not _verify_magic_bytes(dest, ext):
        dest.unlink(missing_ok=True)
        _audit(request, "upload_rejected", f"reason=magic_mismatch ext={ext}")
        raise HTTPException(status_code=400, detail="File content does not match declared file type")

    # Resolve explicit client selection or detect client in memory from filename
    matched_client = None
    if db.is_connected():
        if selected_client_id is not None and selected_client_id > 0:
            matched_client = db._client_public_dict(db.get_client_by_id(selected_client_id))
            if not matched_client:
                dest.unlink(missing_ok=True)
                raise HTTPException(status_code=404, detail=f"Client ID {selected_client_id} not found")
        else:
            matched_client = db.detect_client(filename=safe_name)

    _prune_jobs()
    jobs[job_id] = {
        "job_id":    job_id,
        "filename":  safe_name,
        "status":    "queued",
        "engine":    engine,
        "client_id": selected_client_id,
        "client":    matched_client,
        "saved":     False,
        "result":    None,
        "error":     None,
    }

    _audit(request, "upload_accepted", f"job_id={job_id} engine={engine} client_id={selected_client_id} bytes={total}")
    background_tasks.add_task(_run_ocr, job_id, str(dest), engine, safe_name, selected_client_id)
    return {"job_id": job_id, "status": "queued", "client": matched_client}


@app.get("/api/ocr/status/{job_id}", dependencies=[Depends(_require_api_key)])
async def job_status(job_id: str = FPath(..., pattern=JOB_ID_REGEX, max_length=64)):
    """Poll OCR job status — checks memory first, then DB."""
    if job_id in jobs:
        return jobs[job_id]
    # Server may have reloaded — fall back to DB
    db_row = db.get_job(job_id)
    if db_row is None:
        raise HTTPException(status_code=404, detail="Job not found")
    client_info = (
        {
            "id":      db_row["client_id"],
            "code":    db_row["client_code"],
            "name_ja": db_row["client_name_ja"],
            "name_en": db_row["client_name_en"],
        }
        if db_row.get("client_id")
        else None
    )
    return {
        "job_id":   job_id,
        "filename": db_row.get("filename", ""),
        "status":   db_row.get("status", "unknown"),
        "engine":   db_row.get("engine_requested", "all"),
        "client":   client_info,
        "result":   None,
        "error":    db_row.get("error_message"),
    }


@app.get("/api/ocr/result/{job_id}", dependencies=[Depends(_require_api_key)])
async def job_result(job_id: str = FPath(..., pattern=JOB_ID_REGEX, max_length=64)):
    """Retrieve the full OCR result — checks memory first, then DB."""
    # In-memory (normal path)
    if job_id in jobs:
        job = jobs[job_id]
        if job["status"] != "done":
            raise HTTPException(status_code=202, detail="Job not finished yet")
        return job["result"]
    # Fall back to DB (after server reload)
    db_row = db.get_job(job_id)
    if db_row is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if db_row.get("status") != "done":
        raise HTTPException(status_code=202, detail="Job not finished yet")
    result = db.get_job_result(job_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Result not available")
    return result


class UpdateResultRequest(BaseModel):
    result: dict
    sync_order_items: bool = False


@app.put("/api/ocr/result/{job_id}", dependencies=[Depends(_require_api_key)])
async def update_job_result(
    request: Request,
    payload: UpdateResultRequest,
    job_id: str = FPath(..., pattern=JOB_ID_REGEX, max_length=64),
):
    """Persist manually edited OCR spreadsheet/result data."""
    _check_rate_limit(request, "db_write", max_requests=60, window_s=60)
    in_memory = job_id in jobs
    if in_memory:
        jobs[job_id]["result"] = payload.result
        if isinstance(payload.result, dict) and "client" in payload.result:
            jobs[job_id]["client"] = payload.result.get("client")

    updated_info: dict = {"ok": False, "order_items_saved": 0, "order_items_table": None}
    if db.is_connected():
        updated_info = db.update_job_result(
            job_id,
            payload.result,
            sync_order_items=payload.sync_order_items,
        ) or updated_info

    if not in_memory and not updated_info.get("ok"):
        raise HTTPException(status_code=404, detail="Job not found")

    _audit(
        request,
        "result_update",
        f"job_id={job_id} db={updated_info.get('ok')} "
        f"order_items={updated_info.get('order_items_saved')} "
        f"table={updated_info.get('order_items_table')}",
    )
    return {
        "status": "updated",
        "job_id": job_id,
        "order_items_saved": updated_info.get("order_items_saved", 0),
        "order_items_table": updated_info.get("order_items_table"),
    }


class SaveJobRequest(BaseModel):
    filename:  Optional[str] = Field(default=None, max_length=512)
    engine:    Optional[str] = Field(default=None, max_length=64)
    client_id: Optional[int] = Field(default=None, ge=1)
    result:    Optional[dict] = None


class ClientPayload(BaseModel):
    name_ja:         str = Field(..., min_length=1, max_length=128)
    name_en:         str = Field(default="", max_length=128)
    code:            str = Field(..., min_length=1, max_length=64)
    keywords:        str = Field(default="", max_length=1000)
    header_row:      Optional[int] = Field(default=1, ge=1, le=100)
    heading_columns: Optional[str] = Field(default="", max_length=2000)
    # Optional on create/update; omit to leave existing skip_patterns unchanged on PUT.
    skip_patterns:   Optional[str] = Field(default=None, max_length=2000)


class ClientHeadingPayload(BaseModel):
    header_row:      int = Field(default=1, ge=1, le=100)
    heading_columns: str = Field(default="", max_length=2000)
    skip_patterns:   str = Field(default="", max_length=2000)


class BulkDeleteRequest(BaseModel):
    job_ids: list[constr(pattern=JOB_ID_REGEX, max_length=64)] = Field(..., min_length=1, max_length=200)


@app.post("/api/ocr/save/{job_id}", dependencies=[Depends(_require_api_key)])
async def save_ocr_job(
    request: Request,
    job_id: str = FPath(..., pattern=JOB_ID_REGEX, max_length=64),
    payload: Optional[SaveJobRequest] = Body(default=None),
):
    """Persist an extracted OCR result to MySQL when Save is clicked, using explicit or auto-detected client."""
    _check_rate_limit(request, "db_write", max_requests=60, window_s=60)
    if not db.is_connected():
        # One reconnect attempt — common after MariaDB restart.
        try:
            db.init_db()
        except Exception:
            pass
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")

    job = jobs.get(job_id)
    req_client_id = payload.client_id if payload and payload.client_id else None
    if job is not None:
        if job.get("status") != "done":
            raise HTTPException(status_code=409, detail="OCR extraction is not finished yet")
        result = (payload.result if payload and payload.result else None) or job.get("result")
        filename = (payload.filename if payload and payload.filename else None) or job.get("filename") or ""
        engine = (payload.engine if payload and payload.engine else None) or job.get("engine") or "all"
        if req_client_id is None and job.get("client_id"):
            req_client_id = job.get("client_id")
    else:
        if payload is None or not payload.result:
            raise HTTPException(status_code=404, detail="Extracted job not found in memory")
        result = payload.result
        filename = payload.filename or result.get("filename") or "unknown"
        engine = payload.engine or result.get("primary_engine") or result.get("engine") or "all"

    if not result:
        raise HTTPException(status_code=400, detail="No extracted OCR result available to save")
    if isinstance(result, dict):
        # Drop ephemeral filesystem hints — not needed in DB and can break JSON dumps.
        result = dict(result)
        result.pop("_hai_pdf", None)
        result.pop("source_path", None)
        result.pop("pdf_path", None)
        result.pop("file_path", None)
        result.pop("_wald_image", None)
        if not result.get("job_id"):
            result["job_id"] = job_id

    try:
        saved_info = db.save_extracted_job(
            job_id=job_id,
            filename=filename,
            engine=engine,
            result=result,
            client_id=req_client_id,
        )
    except RuntimeError:
        raise HTTPException(status_code=503, detail="Database service unavailable")
    except Exception:
        logger.exception("Failed to save OCR job %s", job_id)
        raise HTTPException(status_code=500, detail="Failed to save OCR job")

    if job is not None:
        job["saved"] = True
        if saved_info.get("client"):
            job["client"] = saved_info["client"]

    return {
        "status":   "saved",
        "job_id":   saved_info["job_id"],
        "filename": saved_info["filename"],
        "client":   saved_info["client"],
    }


@app.get("/api/health")
async def health(request: Request):
    # Minimal health response for unauthenticated container probes; full details only when logged in
    if not _get_authenticated_user(request):
        return {"status": "ok"}
    from backend.ocr_engine import _check_gpu
    return {
        "status":        "ok",
        "engines":       ["PaddleOCR", "Docling", "DeepSeek-OCR"],
        "database":      "connected" if db.is_connected() else "disconnected",
        "gpu_available": _check_gpu(),
    }


@app.post("/api/db/reconnect", dependencies=[Depends(_require_api_key)])
async def db_reconnect(request: Request):
    """Re-attempt database connection (useful when DB was down at startup)."""
    _check_rate_limit(request, "db_write", max_requests=20, window_s=60)
    loop = asyncio.get_event_loop()
    connected = await loop.run_in_executor(None, db.init_db)
    _audit(request, "db_reconnect", f"connected={connected}")
    return {
        "connected": connected,
        "database":  "connected" if connected else "disconnected",
    }


# ---------------------------------------------------------------------------
# DB-backed history & statistics endpoints
# ---------------------------------------------------------------------------

def _serialize_dates(row: dict) -> dict:
    for k, v in row.items():
        if hasattr(v, "isoformat"):
            row[k] = v.isoformat()
    return row


def _enrich_client_row(row: dict) -> dict:
    """Attach read-only OCR profile label (code-only extractors)."""
    from backend.client_ocr import profile_for_code
    out = _serialize_dates(row)
    code = str(out.get("code") or "")
    profile = profile_for_code(code) or "generic"
    out["ocr_profile"] = profile
    out["ocr_profile_label"] = {
        "haibukiya_layout": "専用OCR（灰吹屋レイアウト）",
        "wald": "専用OCR（ワールドデリカ）",
        "greenwald": "専用OCR（グリーンワルド様）",
        "santoku": "専用OCR（三徳）",
        "rosen": "専用OCR（ローゼン）",
        "joso": "専用OCR（常総）",
        "fusui": "専用OCR（風水プロジェクト）",
        "nanohana": "専用OCR（なのはな）",
        "generic": "汎用（見出し/スキップ設定）",
    }.get(profile, profile)
    return out


@app.get("/api/db/clients", dependencies=[Depends(_require_api_key)])
async def list_clients():
    """Return all registered clients from `ocr_clients` with job counts + OCR profile."""
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    return [_enrich_client_row(r) for r in db.list_clients(with_counts=True)]


@app.get("/api/db/clients/{client_id}", dependencies=[Depends(_require_api_key)])
async def get_client(client_id: int):
    """Read one client including heading/skip settings and OCR profile."""
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    row = db.get_client_by_id(client_id)
    if not row:
        raise HTTPException(status_code=404, detail="Client not found")
    return _enrich_client_row(row)


@app.post("/api/db/clients", dependencies=[Depends(_require_api_key)])
async def create_client(request: Request, payload: ClientPayload):
    """Create a new client (identity + heading/skip settings)."""
    _check_rate_limit(request, "db_write", max_requests=60, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    name_ja  = payload.name_ja.strip()
    name_en  = payload.name_en.strip()
    code     = payload.code.strip()
    keywords = payload.keywords.strip()
    if not name_ja or not code:
        raise HTTPException(status_code=400, detail="name_ja and code are required")
    try:
        result = db.add_client(
            name_ja=name_ja,
            name_en=name_en,
            code=code,
            keywords=keywords,
            header_row=payload.header_row or 1,
            heading_columns=payload.heading_columns or "",
            skip_patterns=payload.skip_patterns or "",
        )
        _audit(request, "client_create", f"code={code}")
        return _enrich_client_row(result)
    except Exception:
        logger.exception("Failed to create client code=%s", code)
        raise HTTPException(status_code=500, detail="Failed to create client")


@app.put("/api/db/clients/{client_id}", dependencies=[Depends(_require_api_key)])
async def update_client(request: Request, client_id: int, payload: ClientPayload):
    """Update an existing client (identity + optional heading/skip)."""
    _check_rate_limit(request, "db_write", max_requests=60, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    name_ja  = payload.name_ja.strip()
    name_en  = payload.name_en.strip()
    code     = payload.code.strip()
    keywords = payload.keywords.strip()
    if not name_ja or not code:
        raise HTTPException(status_code=400, detail="name_ja and code are required")
    updated = db.update_client(
        client_id,
        name_ja=name_ja,
        name_en=name_en,
        code=code,
        keywords=keywords,
        header_row=payload.header_row or 1,
        heading_columns=payload.heading_columns or "",
        skip_patterns=payload.skip_patterns,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Client not found")
    _audit(request, "client_update", f"client_id={client_id}")
    row = db.get_client_by_id(client_id) or {"id": client_id}
    return {"updated": True, **_enrich_client_row(row)}


@app.put("/api/db/clients/{client_id}/heading-format", dependencies=[Depends(_require_api_key)])
async def update_client_heading_format_endpoint(request: Request, client_id: int, payload: ClientHeadingPayload):
    """Update only the heading format (header_row and heading_columns) for a client."""
    _check_rate_limit(request, "db_write", max_requests=60, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    updated = db.update_client_heading_format(
        client_id=client_id,
        header_row=payload.header_row,
        heading_columns=payload.heading_columns,
        skip_patterns=payload.skip_patterns,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Client not found")
    _audit(request, "client_heading_format_update", f"client_id={client_id} header_row={payload.header_row}")
    return {
        "updated": True,
        "id": client_id,
        "header_row": payload.header_row,
        "heading_columns": payload.heading_columns,
        "skip_patterns": payload.skip_patterns,
    }


@app.delete("/api/db/clients/{client_id}", dependencies=[Depends(_require_api_key)])
async def delete_client(request: Request, client_id: int):
    """Delete a client (jobs' client_id becomes NULL)."""
    _check_rate_limit(request, "db_write", max_requests=60, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    deleted = db.delete_client_by_id(client_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Client not found")
    _audit(request, "client_delete", f"client_id={client_id}")
    return {"deleted": True, "id": client_id}


class SendOrderPayload(BaseModel):
    client_id: int = Field(..., ge=1)
    job_ids: list[str] = Field(..., min_length=1)
    note: Optional[str] = Field(default="", max_length=255)


class DeleteOrderItemsPayload(BaseModel):
    client_code: str = Field(..., min_length=1, max_length=64)
    item_ids: list[int] = Field(..., min_length=1)


class ClearClientOrderItemsPayload(BaseModel):
    client_code: str = Field(..., min_length=1, max_length=64)
    status: str = Field(default="all", pattern="^(pending|sent|all)$")


@app.post("/api/db/order-items/delete", dependencies=[Depends(_require_api_key)])
async def api_delete_order_items(request: Request, payload: DeleteOrderItemsPayload):
    """Delete selected rows by id from order_items_<client_code>."""
    _check_rate_limit(request, "db_write", max_requests=60, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    try:
        result = db.delete_order_items_by_ids(
            client_code=payload.client_code,
            item_ids=payload.item_ids,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    _audit(
        request,
        "order_items_delete",
        f"client={result.get('client_code')} deleted={result.get('deleted')}",
    )
    return result


@app.post("/api/db/order-items/clear", dependencies=[Depends(_require_api_key)])
async def api_clear_client_order_items(request: Request, payload: ClearClientOrderItemsPayload):
    """Clear rows from a single client's order_items table (keeps ocr_clients & ocr_jobs)."""
    _check_rate_limit(request, "db_write", max_requests=30, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    try:
        result = db.clear_client_order_items(
            client_code=payload.client_code,
            status=payload.status,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    _audit(
        request,
        "order_items_clear_client",
        f"client={result.get('client_code')} status={payload.status} deleted={result.get('deleted')}",
    )
    return result


@app.post("/api/db/order-items/clear-all", dependencies=[Depends(_require_api_key)])
async def api_clear_all_order_items(request: Request):
    """Clear all order_items_* tables and order_send_log (keeps ocr_clients & ocr_jobs)."""
    _check_rate_limit(request, "db_write", max_requests=10, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    try:
        result = db.clear_all_order_items()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    _audit(
        request,
        "order_items_clear_all",
        f"tables={result.get('tables_cleared')} deleted_items={result.get('deleted_items')} deleted_logs={result.get('deleted_logs')}",
    )
    return result


@app.get("/api/db/order-items/counts", dependencies=[Depends(_require_api_key)])
async def api_order_items_counts(request: Request):
    """Return pending/sent/total order_items counts per client_code for 発注送信."""
    _check_rate_limit(request, "db_read", max_requests=120, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    return db.get_order_items_counts()


@app.get("/api/db/order-items", dependencies=[Depends(_require_api_key)])
async def api_list_order_items(
    request: Request,
    client_code: str = Query(..., min_length=1, max_length=64),
    status: str = Query(default="pending", pattern="^(pending|sent|all)$"),
    limit: int = Query(default=500, ge=1, le=2000),
):
    """List saved product lines from order_items_<client_code> for 発注送信.

    Response: { client_code, columns:[{key,label,format?}], items:[...] }
    Columns follow each client's own heading format.
    """
    _check_rate_limit(request, "db_read", max_requests=120, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    try:
        payload = db.list_order_items(client_code=client_code, status=status, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return payload


@app.post("/api/db/order-items/send", dependencies=[Depends(_require_api_key)])
async def api_send_order_items(request: Request, payload: SendOrderPayload):
    """Mark selected jobs' order_items as sent and write order_send_log."""
    _check_rate_limit(request, "db_write", max_requests=60, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    try:
        result = db.send_order_items(
            client_id=payload.client_id,
            job_ids=payload.job_ids,
            note=payload.note or "",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    _audit(
        request,
        "order_send",
        f"client_id={payload.client_id} batch={result.get('batch_id')} items={result.get('item_count')}",
    )
    return result


@app.get("/api/db/jobs", dependencies=[Depends(_require_api_key)])
async def list_jobs(
    request:   Request,
    limit:     int = Query(default=50, ge=1, le=1000),
    offset:    int = Query(default=0,  ge=0),
    client_id: Optional[int] = Query(default=None, ge=1),
):
    """Return recent OCR jobs stored in MySQL (optionally filtered by client_id)."""
    _check_rate_limit(request, "db_read", max_requests=120, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    rows = db.list_jobs(limit=limit, offset=offset, client_id=client_id)
    return [_serialize_dates(r) for r in rows]


@app.get("/api/db/jobs/{job_id}", dependencies=[Depends(_require_api_key)])
async def db_job_detail(job_id: str = FPath(..., pattern=JOB_ID_REGEX, max_length=64)):
    """Return full DB record for a job including engine sub-results and tables."""
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    row = db.get_job(job_id)
    if not row:
        raise HTTPException(status_code=404, detail="Job not found in database")
    _serialize_dates(row)
    row["engines"] = db.get_job_engines(job_id)
    row["tables"]  = db.get_job_tables(job_id)
    return row


def _clean_job_files(job_id: str) -> None:
    """Safely unlink uploaded files and result artifacts for a deleted job."""
    for p in UPLOAD_DIR.glob(f"{job_id}.*"):
        try:
            p.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Failed to unlink upload file %s: %s", p, exc)
    for p in RESULT_DIR.glob(f"{job_id}.*"):
        try:
            p.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Failed to unlink result file %s: %s", p, exc)


@app.delete("/api/db/jobs", dependencies=[Depends(_require_api_key)])
async def delete_jobs_bulk(job_ids: list[str] = None, body: dict = None):
    """Bulk delete jobs by a list of job_ids passed as JSON body."""
    from fastapi import Body
    raise HTTPException(status_code=405, detail="Use POST /api/db/jobs/bulk-delete")


@app.post("/api/db/jobs/bulk-delete", dependencies=[Depends(_require_api_key)])
async def bulk_delete_jobs(request: Request, payload: BulkDeleteRequest):
    """Permanently delete multiple jobs. Body: {\"job_ids\": [\"...\", ...]}"""
    _check_rate_limit(request, "db_write", max_requests=30, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    job_ids = payload.job_ids
    deleted = db.delete_jobs_bulk(job_ids)
    for jid in job_ids:
        jobs.pop(jid, None)
        _clean_job_files(jid)
    _audit(request, "jobs_bulk_delete", f"requested={len(job_ids)} deleted={deleted}")
    return {"deleted": deleted, "requested": len(job_ids)}


@app.delete("/api/db/jobs/{job_id}", dependencies=[Depends(_require_api_key)])
async def delete_job(
    request: Request,
    job_id: str = FPath(..., pattern=JOB_ID_REGEX, max_length=64),
):
    """Permanently delete a job and its child rows from the database."""
    _check_rate_limit(request, "db_write", max_requests=60, window_s=60)
    if not db.is_connected():
        raise HTTPException(status_code=503, detail="Database not connected")
    deleted = db.delete_job(job_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Job not found")
    # Also remove from in-memory registry and disk if present
    jobs.pop(job_id, None)
    _clean_job_files(job_id)
    _audit(request, "job_delete", f"job_id={job_id}")
    return {"deleted": True, "job_id": job_id}


@app.get("/api/db/stats", dependencies=[Depends(_require_api_key)])
async def db_statistics(request: Request):
    """Return aggregate statistics from the MySQL database."""
    _check_rate_limit(request, "db_read", max_requests=120, window_s=60)
    return db.db_stats()


@app.get("/api/ocr/export/{job_id}", dependencies=[Depends(_require_api_key)])
async def export_job_result(
    request: Request,
    job_id: str = FPath(..., pattern=JOB_ID_REGEX, max_length=64),
    format: str = Query(default="csv", pattern=r"^(csv|tsv|json|txt|md|xlsx)$"),
    encoding: str = Query(default="utf-8", pattern=r"^(utf-8|shift_jis|cp932)$"),
):
    """
    Export OCR result table or text with specified format and character encoding.
    Supports Shift_JIS/CP932 for seamless import into Japanese accounting software (Yayoi, Bugyo, etc.).
    """
    _check_rate_limit(request, "db_read", max_requests=60, window_s=60)
    res = None
    if job_id in jobs and jobs[job_id].get("status") == "done":
        res = jobs[job_id].get("result")
    if res is None and db.is_connected():
        res = db.get_job_result(job_id)
    if not res:
        raise HTTPException(status_code=404, detail="OCR result not found or not finished")

    filename_base = (res.get("filename") or f"ocr_{job_id}").rsplit(".", 1)[0]

    rows: list[dict] = []
    tables = res.get("tables") or []

    # Priority 1: paddle_extracted_rows — best for image/PDF with client heading config
    if isinstance(res.get("paddle_extracted_rows"), list) and res["paddle_extracted_rows"]:
        rows = [r for r in res["paddle_extracted_rows"] if isinstance(r, dict)]
    else:
        # Priority 2: client_extracted_rows from Docling tables
        for tbl in tables:
            if isinstance(tbl, dict):
                ex = tbl.get("client_extracted_rows")
                if isinstance(ex, list) and ex and isinstance(ex[0], dict):
                    rows = ex
                    break
        # Priority 3: raw table data
        if not rows:
            if tables and isinstance(tables[0], dict) and tables[0].get("data"):
                rows = tables[0].get("data", [])
            elif res.get("custom_sheets"):
                cs = res["custom_sheets"][0]
                sheet_rows = cs.get("rows", [])
                hdr_idx = cs.get("headerIdx", 0)
                if len(sheet_rows) > hdr_idx:
                    headers = [str(c) for c in sheet_rows[hdr_idx]]
                    for r in sheet_rows[hdr_idx + 1:]:
                        row_dict = {headers[i] if i < len(headers) else f"col_{i}": str(v) for i, v in enumerate(r)}
                        rows.append(row_dict)

    enc = "cp932" if encoding.lower() in ("shift_jis", "cp932") else "utf-8"

    import urllib.parse
    def _build_content_disposition(ext_str: str) -> str:
        safe_ascii = re.sub(r"[^a-zA-Z0-9_\-.]", "_", filename_base).strip("_") or "export"
        quoted = urllib.parse.quote(f"{filename_base}.{ext_str}")
        return f'attachment; filename="{safe_ascii}.{ext_str}"; filename*=UTF-8\'\'{quoted}'

    if format in ("csv", "tsv"):
        delimiter = "\t" if format == "tsv" else ","
        output = io.StringIO()
        if rows:
            fieldnames = list(rows[0].keys())
            writer = csv.DictWriter(output, fieldnames=fieldnames, delimiter=delimiter, lineterminator="\r\n")
            writer.writeheader()
            for r in rows:
                writer.writerow(r)
        else:
            text = res.get("fused_text") or res.get("text") or ""
            output.write(text)

        content_bytes = output.getvalue().encode(enc, errors="replace")
        ext = "tsv" if format == "tsv" else "csv"
        media_type = "text/tab-separated-values" if format == "tsv" else "text/csv"
        return Response(
            content=content_bytes,
            media_type=f"{media_type}; charset={enc}",
            headers={"Content-Disposition": _build_content_disposition(ext)},
        )
    elif format == "json":
        json_str = json.dumps(res, ensure_ascii=(enc != "utf-8"), indent=2)
        return Response(
            content=json_str.encode(enc, errors="replace"),
            media_type=f"application/json; charset={enc}",
            headers={"Content-Disposition": _build_content_disposition("json")},
        )
    elif format == "xlsx":
        import openpyxl
        from openpyxl.styles import Alignment, Font, PatternFill
        wb = openpyxl.Workbook()
        wb.remove(wb.active)

        custom_sheets = res.get("custom_sheets") or []
        # なのはな: exact printed 2-row header (merges / borders / MS PGothic).
        nano_sheet = next(
            (
                cs for cs in custom_sheets
                if isinstance(cs, dict) and (
                    cs.get("nanohana_layout")
                    or "なのはな" in str(cs.get("name") or "")
                )
            ),
            None,
        )
        if nano_sheet and isinstance(nano_sheet.get("rows"), list) and len(nano_sheet["rows"]) >= 1:
            from backend.nanohana_excel import write_nanohana_workbook
            dates = nano_sheet.get("nanohana_dates") or []
            body = [list(r) for r in nano_sheet["rows"]]
            wb = write_nanohana_workbook(body, dates=dates or None)
        elif custom_sheets:
            for cs in custom_sheets:
                sheet_name = str(cs.get("name") or "Sheet")[:31]
                ws = wb.create_sheet(title=sheet_name)
                hdr_idx = cs.get("headerIdx", 0) if cs.get("hasHeader") else -1
                for ri, row_data in enumerate(cs.get("rows", [])):
                    for ci, cell_val in enumerate(row_data):
                        cell = ws.cell(row=ri + 1, column=ci + 1, value=str(cell_val) if cell_val is not None else "")
                        if ri == hdr_idx:
                            cell.font = Font(bold=True)
                            cell.fill = PatternFill("solid", fgColor="DDEEFF")
                        cell.alignment = Alignment(wrap_text=False)
        elif rows:
            ws = wb.create_sheet(title="OCR Data")
            if rows:
                headers = list(rows[0].keys())
                for ci, h in enumerate(headers):
                    cell = ws.cell(row=1, column=ci + 1, value=h)
                    cell.font = Font(bold=True)
                    cell.fill = PatternFill("solid", fgColor="DDEEFF")
                for ri, row_dict in enumerate(rows, start=2):
                    for ci, h in enumerate(headers):
                        ws.cell(row=ri, column=ci + 1, value=str(row_dict.get(h, "")))
        else:
            ws = wb.create_sheet(title="OCR Text")
            ws.cell(row=1, column=1, value=res.get("fused_text") or res.get("text") or "")

        if not wb.sheetnames:
            wb.create_sheet(title="Empty")

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return Response(
            content=buf.read(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": _build_content_disposition("xlsx")},
        )
    else:
        text = (res.get("markdown") if format == "md" else (res.get("fused_text") or res.get("text") or "")) or ""
        ext = "md" if format == "md" else "txt"
        return Response(
            content=text.encode(enc, errors="replace"),
            media_type=f"text/plain; charset={enc}",
            headers={"Content-Disposition": _build_content_disposition(ext)},
        )


class _BatchExportRequest(BaseModel):
    job_ids: list[str] = Field(default_factory=list, max_length=100)


@app.post("/api/ocr/export-batch", dependencies=[Depends(_require_api_key)])
async def export_batch_jobs(
    request: Request,
    body: _BatchExportRequest,
):
    """Export multiple OCR results as a single multi-sheet Excel workbook (one sheet per job)."""
    _check_rate_limit(request, "db_read", max_requests=10, window_s=60)

    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    sheet_names_used: set[str] = set()

    id_pat = re.compile(r'^[a-zA-Z0-9_\-]{1,64}$')
    for job_id in body.job_ids[:50]:
        if not id_pat.match(job_id):
            continue
        res = None
        if job_id in jobs and jobs[job_id].get("status") == "done":
            res = jobs[job_id].get("result")
        if res is None and db.is_connected():
            res = db.get_job_result(job_id)
        if not res:
            continue

        base_name = (res.get("filename") or f"job_{job_id}").rsplit(".", 1)[0]

        def _unique_sheet(name: str, used: set) -> str:
            n = name[:31]
            if n not in used:
                used.add(n)
                return n
            for i in range(2, 999):
                candidate = f"{name[:28]}_{i}"[:31]
                if candidate not in used:
                    used.add(candidate)
                    return candidate
            return name[:31]

        custom_sheets = res.get("custom_sheets") or []
        tables = res.get("tables") or []
        rows: list[dict] = []
        if isinstance(res.get("paddle_extracted_rows"), list) and res["paddle_extracted_rows"]:
            rows = [r for r in res["paddle_extracted_rows"] if isinstance(r, dict)]
        else:
            for tbl in tables:
                if isinstance(tbl, dict):
                    ex = tbl.get("client_extracted_rows")
                    if isinstance(ex, list) and ex and isinstance(ex[0], dict):
                        rows = ex
                        break
            if not rows and tables and isinstance(tables[0], dict) and tables[0].get("data"):
                rows = tables[0]["data"]
        if not rows and custom_sheets:
            cs0 = custom_sheets[0]
            sheet_rows = cs0.get("rows", [])
            hdr_idx = cs0.get("headerIdx", 0)
            if len(sheet_rows) > hdr_idx:
                headers = [str(c) for c in sheet_rows[hdr_idx]]
                for r in sheet_rows[hdr_idx + 1:]:
                    rows.append({headers[i] if i < len(headers) else f"col_{i}": str(v) for i, v in enumerate(r)})

        if custom_sheets:
            for cs in custom_sheets:
                cs_label = str(cs.get("name") or "Sheet")
                ws_name = _unique_sheet(f"{base_name[:20]}_{cs_label[:8]}", sheet_names_used)
                ws = wb.create_sheet(title=ws_name)
                hdr_i = cs.get("headerIdx", 0) if cs.get("hasHeader") else -1
                for ri, row_data in enumerate(cs.get("rows", [])):
                    for ci, cell_val in enumerate(row_data):
                        cell = ws.cell(row=ri + 1, column=ci + 1, value=str(cell_val) if cell_val is not None else "")
                        if ri == hdr_i:
                            cell.font = Font(bold=True)
                            cell.fill = PatternFill("solid", fgColor="DDEEFF")
                        cell.alignment = Alignment(wrap_text=False)
        elif rows:
            ws = wb.create_sheet(title=_unique_sheet(base_name, sheet_names_used))
            headers = list(rows[0].keys())
            for ci, h in enumerate(headers):
                cell = ws.cell(row=1, column=ci + 1, value=h)
                cell.font = Font(bold=True)
                cell.fill = PatternFill("solid", fgColor="DDEEFF")
            for ri, row_dict in enumerate(rows, start=2):
                for ci, h in enumerate(headers):
                    ws.cell(row=ri, column=ci + 1, value=str(row_dict.get(h, "")))
        else:
            ws = wb.create_sheet(title=_unique_sheet(base_name, sheet_names_used))
            ws.cell(row=1, column=1, value=res.get("fused_text") or res.get("text") or "")

    if not wb.sheetnames:
        wb.create_sheet(title="Empty")

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    from datetime import date as _date
    today_str = _date.today().strftime("%Y%m%d")
    return Response(
        content=buf.read(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="ocr_batch_{today_str}.xlsx"'},
    )


# ---------------------------------------------------------------------------
# Background OCR task
# ---------------------------------------------------------------------------

OCR_TIMEOUT_S = 300  # 5 minutes


async def _run_ocr(
    job_id: str,
    file_path: str,
    engine: str,
    filename: str = "",
    client_id: Optional[int] = None,
):
    jobs[job_id]["status"] = "processing"
    if db.is_connected():
        try:
            db.save_job_processing(job_id)
        except Exception as exc:
            logger.warning("Failed to update job %s to processing in DB: %s", job_id, exc)

    # Fetch client data before OCR so engine can use heading/keyword hints.
    pre_client: Optional[dict] = None
    if db.is_connected() and client_id is not None and client_id > 0:
        pre_client = db.get_client_by_id(client_id)

    try:
        loop = asyncio.get_event_loop()
        result = await asyncio.wait_for(
            loop.run_in_executor(_ocr_executor, _sync_ocr, file_path, engine, pre_client),
            timeout=OCR_TIMEOUT_S,
        )
        if isinstance(result, dict):
            result["job_id"] = job_id
            if filename:
                result["filename"] = filename
            # Keep source PDF path so client extractors (三徳 native tables / raster)
            # can re-run during formatting even if the engine popped `_hai_pdf`.
            result["_hai_pdf"] = file_path
            result["source_path"] = file_path
            matched_client = None
            matched_mode = "auto"
            if db.is_connected():
                if client_id is not None and client_id > 0:
                    matched_client = pre_client or db.get_client_by_id(client_id)
                    matched_mode = "manual"
                if not matched_client:
                    matched_client = db.detect_client_for_result(result, filename=filename)
                    matched_mode = "auto"
            if matched_client:
                db.apply_client_ocr_formatting(
                    result,
                    matched_client,
                    filename=filename,
                    matched_mode=matched_mode,
                )
                jobs[job_id]["client"] = result.get("client") or matched_client
            # Don't persist ephemeral filesystem hints into API responses.
            result.pop("_hai_pdf", None)
        jobs[job_id]["result"] = result
        jobs[job_id]["status"] = "done"
    except asyncio.TimeoutError:
        logger.error("OCR timed out after %ds for job %s", OCR_TIMEOUT_S, job_id)
        err_msg = f"Processing timed out ({OCR_TIMEOUT_S}s)"
        jobs[job_id]["status"] = "error"
        jobs[job_id]["error"]  = err_msg
        if db.is_connected():
            try:
                db.save_job_error(job_id, err_msg)
            except Exception:
                pass
    except Exception:
        logger.exception("OCR failed for job %s", job_id)
        jobs[job_id]["status"] = "error"
        jobs[job_id]["error"]  = "OCR processing failed"
        if db.is_connected():
            try:
                db.save_job_error(job_id, "OCR processing failed")
            except Exception:
                pass


def _sync_ocr(file_path: str, engine: str, client_data: Optional[dict] = None) -> dict:
    from backend.ocr_engine import process_file
    return process_file(file_path, engines=engine, client_data=client_data)
