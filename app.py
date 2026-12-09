"""Chaddinox — cinema ticket booking application.

Storage is a single JSON document guarded by an inter-process file lock and
atomic writes. All timestamps are stored as ``YYYY-MM-DD HH:MM:SS`` strings.
"""
from __future__ import annotations

import fcntl
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import shutil
import string
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
from urllib.parse import urljoin, urlparse

import qrcode
import qrcode.image.svg
import requests
from fpdf import FPDF
from flask import (
    Flask,
    Response,
    current_app,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from flask.sessions import SecureCookieSessionInterface
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
APP_VERSION = "2.6.0"
SECRET_KEY_FILE = os.path.join(BASE_DIR, ".secret_key")


def load_secret_key(path: str | None = None) -> str:
    """Return a stable secret key, persisting an auto-generated one.

    A per-process random key (the previous behaviour) invalidates every session
    when the app restarts or runs with several workers, which shows up as random
    "session expired" errors on login and admin forms.
    """
    env_key = (os.environ.get("SECRET_KEY") or "").strip()
    if env_key:
        return env_key
    key_path = path or SECRET_KEY_FILE
    try:
        with open(key_path, "r", encoding="utf-8") as handle:
            stored = handle.read().strip()
        if len(stored) >= 32:
            return stored
    except OSError:
        pass
    key = secrets.token_hex(32)
    try:
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(key)
    except OSError:
        pass
    return key


class SchemeAwareSessionInterface(SecureCookieSessionInterface):
    """Mark the session cookie Secure only when the request used HTTPS.

    A static SESSION_COOKIE_SECURE=1 silently drops the cookie on plain HTTP LAN
    addresses (every POST then fails the CSRF check); 0 would omit the flag
    behind an HTTPS reverse proxy. Detecting the scheme per request handles both.
    """

    def get_cookie_secure(self, app: Flask) -> bool:
        try:
            return bool(request.is_secure)
        except RuntimeError:
            return False

    def get_expiration_time(self, app: Flask, session) -> datetime | None:
        if not session.permanent:
            return None
        days = (
            app.config["REMEMBER_LIFETIME_DAYS"]
            if session.get("_remember")
            else app.config["SESSION_LIFETIME_DAYS"]
        )
        return datetime.now(timezone.utc) + timedelta(days=days)


try:  # optional convenience: load .env when python-dotenv is installed
    from dotenv import load_dotenv

    load_dotenv(os.path.join(BASE_DIR, ".env"))
except ImportError:  # pragma: no cover - optional dependency
    pass
DEFAULT_DB_PATH = os.path.join(BASE_DIR, "db.json")
UPLOAD_FOLDER = os.path.join(BASE_DIR, "static", "uploads", "posters")

ALLOWED_IMAGE_EXTS = {"png", "jpg", "jpeg", "webp", "gif"}
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_TICKETS_PER_BOOKING = 10

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,30}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")
COUPON_RE = re.compile(r"^[A-Z0-9_-]{3,24}$")
PHONE_RE = re.compile(r"^[0-9+()\-\s]{6,20}$")

BOOKING_STATUSES = ("pending", "verified", "used", "cancelled", "rejected")
PAYMENT_STATUSES = ("pending", "paid")
MOVIE_STATUSES = ("published", "hidden")


# --------------------------------------------------------------------------- #
# JSON storage
# --------------------------------------------------------------------------- #
class StorageError(RuntimeError):
    """Raised when the data file cannot be read safely."""


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float = 0.0) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def empty_db() -> dict:
    return {
        "users": [],
        "movies": [],
        "bookings": [],
        "coupons": [],
        "messages": [],
        "settings": {
            "cfb_token": os.environ.get("CFB_TOKEN", ""),
            "cfb_base_url": os.environ.get("CFB_BASE_URL", "https://cfb.com"),
            "cfb_sandbox": _env_flag(
                "CFB_SANDBOX", not bool(os.environ.get("CFB_TOKEN", ""))
            ),
            "cfb_webhook_secret": os.environ.get("CFB_WEBHOOK_SECRET", ""),
            "business_name": os.environ.get("BUSINESS_NAME", "Chaddinox Cinema"),
            "business_address": os.environ.get("BUSINESS_ADDRESS", ""),
            "business_phone": os.environ.get("BUSINESS_PHONE", ""),
            "business_email": os.environ.get("BUSINESS_EMAIL", ""),
            "business_tax_id": os.environ.get("BUSINESS_TAX_ID", ""),
            "tax_rate": _env_float("TAX_RATE", 0.0),
            "bill_prefix": os.environ.get("BILL_PREFIX", "INV"),
            "bill_footer": os.environ.get(
                "BILL_FOOTER", "Thank you for choosing Chaddinox."
            ),
            "invoice_counter": 0,
            "currency": "BRAD",
        },
        "bills": [],
    }


def _normalise_db(data: dict) -> dict:
    if not isinstance(data, dict):
        raise StorageError("Database root must be an object.")
    for key in ("users", "movies", "bookings", "coupons", "messages", "bills"):
        if not isinstance(data.get(key), list):
            data[key] = []
    if not isinstance(data.get("settings"), dict):
        data["settings"] = {}
    data["settings"].setdefault("cfb_token", os.environ.get("CFB_TOKEN", ""))
    data["settings"].setdefault("cfb_base_url", "https://cfb.com")
    data["settings"].setdefault(
        "cfb_sandbox",
        _env_flag("CFB_SANDBOX", not bool(data["settings"].get("cfb_token"))),
    )
    data["settings"].setdefault("cfb_webhook_secret", os.environ.get("CFB_WEBHOOK_SECRET", ""))
    data["settings"].setdefault("business_name", os.environ.get("BUSINESS_NAME", "Chaddinox Cinema"))
    data["settings"].setdefault("business_address", os.environ.get("BUSINESS_ADDRESS", ""))
    data["settings"].setdefault("business_phone", os.environ.get("BUSINESS_PHONE", ""))
    data["settings"].setdefault("business_email", os.environ.get("BUSINESS_EMAIL", ""))
    data["settings"].setdefault("business_tax_id", os.environ.get("BUSINESS_TAX_ID", ""))
    data["settings"].setdefault("tax_rate", _env_float("TAX_RATE", 0.0))
    data["settings"].setdefault("bill_prefix", os.environ.get("BILL_PREFIX", "INV"))
    data["settings"].setdefault(
        "bill_footer", os.environ.get("BILL_FOOTER", "Thank you for choosing Chaddinox.")
    )
    data["settings"].setdefault("invoice_counter", 0)
    data["settings"].setdefault("currency", "BRAD")
    return data


class JsonStore:
    """Thread- and process-safe JSON document store with atomic writes."""

    def __init__(self, path: str):
        self.path = path
        self.lock_path = f"{path}.lock"
        self._thread_lock = threading.RLock()
        self._local = threading.local()

    # -- locking ----------------------------------------------------------- #
    @contextmanager
    def _locked(self, exclusive: bool):
        depth = getattr(self._local, "depth", 0)
        if depth:
            self._local.depth = depth + 1
            try:
                yield
            finally:
                self._local.depth -= 1
            return

        with self._thread_lock:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            handle = open(self.lock_path, "a+")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
                self._local.depth = 1
                yield
            finally:
                self._local.depth = 0
                fcntl.flock(handle, fcntl.LOCK_UN)
                handle.close()

    # -- IO ---------------------------------------------------------------- #
    def _read_unlocked(self) -> dict:
        if not os.path.exists(self.path):
            return empty_db()
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                return _normalise_db(json.load(handle))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            backup = f"{self.path}.corrupt-{int(time.time())}"
            try:
                shutil.copy2(self.path, backup)
            except OSError:
                pass
            raise StorageError(
                f"Data file is not valid JSON. A copy was kept at {backup}."
            ) from exc

    def _write_unlocked(self, data: dict) -> None:
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        tmp_path = f"{self.path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, self.path)

    # -- public API -------------------------------------------------------- #
    def read(self) -> dict:
        with self._locked(exclusive=False):
            return self._read_unlocked()

    def write(self, data: dict) -> None:
        with self._locked(exclusive=True):
            self._write_unlocked(data)

    @contextmanager
    def transaction(self):
        """Yield a mutable document; persist it only if the block succeeds."""
        with self._locked(exclusive=True):
            data = self._read_unlocked()
            yield data
            self._write_unlocked(data)


def get_store() -> JsonStore:
    return current_app.extensions["chaddinox_store"]


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_ts(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _next_id(rows: list) -> int:
    return max((row.get("id", 0) for row in rows), default=0) + 1


# --------------------------------------------------------------------------- #
# Read helpers
# --------------------------------------------------------------------------- #
def db_all(collection: str) -> list:
    return list(get_store().read().get(collection, []))


def db_find(collection: str, **filters) -> list:
    return [
        row
        for row in db_all(collection)
        if all(row.get(key) == value for key, value in filters.items())
    ]


def db_find_one(collection: str, **filters):
    rows = db_find(collection, **filters)
    return rows[0] if rows else None


def db_find_like(collection: str, term: str, fields) -> list:
    term = (term or "").lower()
    results = []
    for row in db_all(collection):
        if any(term in str(row.get(field, "")).lower() for field in fields):
            results.append(row)
    return results


def db_settings() -> dict:
    return dict(get_store().read().get("settings", {}))


def db_insert(collection: str, record: dict) -> int:
    with get_store().transaction() as data:
        rows = data.setdefault(collection, [])
        record["id"] = _next_id(rows)
        record.setdefault("created_at", _now())
        rows.append(record)
    return record["id"]


def db_update(collection: str, record_id: int, **updates) -> bool:
    with get_store().transaction() as data:
        for row in data.get(collection, []):
            if row.get("id") == record_id:
                row.update(updates)
                return True
    return False


def db_delete(collection: str, record_id: int) -> bool:
    with get_store().transaction() as data:
        rows = data.get(collection, [])
        remaining = [row for row in rows if row.get("id") != record_id]
        data[collection] = remaining
        return len(remaining) != len(rows)


def db_update_settings(**updates) -> None:
    with get_store().transaction() as data:
        data.setdefault("settings", {}).update(updates)


def mark_booking_paid(booking_id: int) -> None:
    booking = db_find_one("bookings", id=booking_id)
    updates = {"payment_status": "paid"}
    if (
        current_app.config["AUTO_CONFIRM_TICKETS"]
        and booking
        and booking.get("verification_status") == "pending"
    ):
        updates.update(verification_status="verified", verified_at=_now(), verified_by="auto")
    db_update("bookings", booking_id, **updates)


def auto_confirm_paid_bookings() -> int:
    """Confirm paid tickets that are still pending (covers data from older versions)."""
    if not current_app.config["AUTO_CONFIRM_TICKETS"]:
        return 0
    confirmed = 0
    for booking in db_all("bookings"):
        if (
            booking.get("payment_status") == "paid"
            and booking.get("verification_status") == "pending"
        ):
            db_update(
                "bookings",
                booking["id"],
                verification_status="verified",
                verified_at=booking.get("verified_at") or _now(),
                verified_by=booking.get("verified_by") or "auto",
            )
            confirmed += 1
    return confirmed


# --------------------------------------------------------------------------- #
# Validation helpers
# --------------------------------------------------------------------------- #
def parse_int(value, *, default=None, minimum=None, maximum=None):
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    if minimum is not None and parsed < minimum:
        return default
    if maximum is not None and parsed > maximum:
        return default
    return parsed


def parse_float(value, *, default=None, minimum=None, maximum=None):
    try:
        parsed = float(str(value).strip())
    except (TypeError, ValueError):
        return default
    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        return default
    if minimum is not None and parsed < minimum:
        return default
    if maximum is not None and parsed > maximum:
        return default
    return parsed


def luhn_valid(number: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(number)):
        digit = int(char)
        if index % 2:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def is_safe_url(target: str) -> bool:
    if not target:
        return False
    host_url = urlparse(request.host_url)
    redirect_url = urlparse(urljoin(request.host_url, target))
    return redirect_url.scheme in {"http", "https"} and host_url.netloc == redirect_url.netloc


def is_http_url(value: str) -> bool:
    if not value:
        return True
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


# --------------------------------------------------------------------------- #
# CSRF protection
# --------------------------------------------------------------------------- #
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def csrf_token() -> str:
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


def _csrf_supplied() -> str:
    if request.is_json:
        payload = request.get_json(silent=True) or {}
        return str(payload.get("csrf_token") or request.headers.get("X-CSRF-Token", ""))
    return request.form.get("csrf_token") or request.headers.get("X-CSRF-Token", "")


class CsrfError(Exception):
    """Raised when a state-changing request fails the CSRF check."""


def verify_csrf() -> None:
    expected = session.get("_csrf_token")
    supplied = _csrf_supplied()
    if expected and supplied and secrets.compare_digest(expected, supplied):
        return

    # A login form can outlive its session cookie (restart, another app on the
    # same host, or an expired cookie). Accept a same-origin login POST so the
    # user is not locked out; cross-site submissions still fail.
    if request.endpoint == "login" and not expected:
        origin = request.headers.get("Origin") or request.referrer or ""
        parsed = urlparse(origin)
        if parsed.scheme in {"http", "https"} and parsed.netloc == request.host:
            session["_csrf_token"] = supplied or secrets.token_urlsafe(32)
            current_app.logger.info(
                "Login accepted with a stale CSRF session from %s", request.host
            )
            return

    current_app.logger.warning(
        "CSRF check failed for %s %s (session token %s, submitted token %s, cookies %s)",
        request.method,
        request.path,
        "present" if expected else "missing",
        "present" if supplied else "missing",
        sorted(request.cookies.keys()),
    )
    raise CsrfError(
        "Your session expired or the form was tampered with. Please try again."
    )


def csp_nonce() -> str:
    if not hasattr(g, "csp_nonce"):
        g.csp_nonce = secrets.token_urlsafe(16)
    return g.csp_nonce


# --------------------------------------------------------------------------- #
# Rate limiting (per process; use Redis for multi-instance deployments)
# --------------------------------------------------------------------------- #
class RateLimiter:
    def __init__(self) -> None:
        self._hits: dict[tuple[str, str], list[float]] = {}
        self._lock = threading.Lock()

    def allow(self, bucket: str, key: str, limit: int, window: int) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - window
        with self._lock:
            if len(self._hits) > 5000:
                for old_key in [k for k, v in self._hits.items() if not v or max(v) <= cutoff]:
                    self._hits.pop(old_key, None)
            hits = [stamp for stamp in self._hits.get((bucket, key), []) if stamp > cutoff]
            if len(hits) >= limit:
                self._hits[(bucket, key)] = hits
                return False, max(1, int(hits[0] + window - now))
            hits.append(now)
            self._hits[(bucket, key)] = hits
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


rate_limiter = RateLimiter()


def client_ip() -> str:
    if os.environ.get("TRUST_PROXY_HEADERS", "").lower() in {"1", "true", "yes"}:
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def rate_limit(bucket: str, limit: int, window: int = 900):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if request.method in {"GET", "HEAD", "OPTIONS"}:
                return view(*args, **kwargs)
            allowed, retry_after = rate_limiter.allow(bucket, client_ip(), limit, window)
            if not allowed:
                response = app.response_class(
                    "Too many attempts. Please wait and try again.", status=429
                )
                response.headers["Retry-After"] = str(retry_after)
                return response
            return view(*args, **kwargs)

        return wrapped

    return decorator


# --------------------------------------------------------------------------- #
# Auth helpers
# --------------------------------------------------------------------------- #
def current_user():
    if "current_user" not in g:
        user_id = session.get("user_id")
        g.current_user = db_find_one("users", id=user_id) if user_id else None
    return g.current_user


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user:
            session.clear()
            flash("Please log in to continue.", "warning")
            return redirect(url_for("login", next=request.path))
        if user.get("is_blocked"):
            session.clear()
            flash("Your account has been blocked. Please contact support.", "danger")
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user:
            flash("Admin access required.", "danger")
            return redirect(url_for("login", next=request.path))
        if user.get("is_blocked") or not user.get("is_admin"):
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def start_session(user: dict, permanent: bool) -> None:
    """Create a persistent session; ``permanent`` selects the 1-year lifetime."""
    session.clear()
    session["user_id"] = user["id"]
    session["_remember"] = bool(permanent)
    session.permanent = True
    csrf_token()  # rotate token after privilege change


# --------------------------------------------------------------------------- #
# Form tokens (prevents duplicate booking submissions)
# --------------------------------------------------------------------------- #
def issue_form_token(name: str) -> str:
    token = secrets.token_urlsafe(24)
    session[f"_form_token_{name}"] = token
    return token


def consume_form_token(name: str, supplied: str) -> bool:
    expected = session.pop(f"_form_token_{name}", None)
    return bool(expected) and bool(supplied) and secrets.compare_digest(expected, supplied)


# --------------------------------------------------------------------------- #
# Domain helpers
# --------------------------------------------------------------------------- #
def generate_booking_id() -> str:
    return "CHX-" + "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(7))


def generate_verification_code() -> str:
    return "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(10))


def validate_coupon(code: str):
    """Return ``(coupon, error)`` for an active, unused coupon code."""
    coupon = db_find_one("coupons", code=(code or "").upper(), is_active=True)
    if not coupon:
        return None, "Invalid or inactive coupon code."
    max_uses = int(coupon.get("max_uses", 0) or 0)
    if max_uses > 0 and int(coupon.get("used_count", 0) or 0) >= max_uses:
        return None, "This coupon has reached its usage limit."
    return coupon, None


def apply_coupon_discount(coupon: dict, subtotal: float) -> tuple[float, float]:
    value = float(coupon.get("discount_value", 0) or 0)
    if coupon.get("discount_type") == "percent":
        discount = round(subtotal * min(max(value, 0), 100) / 100, 2)
    else:
        discount = min(max(value, 0), subtotal)
    discount = round(discount, 2)
    return max(0.0, round(subtotal - discount, 2)), discount


def release_expired_holds(data: dict, hold_minutes: int) -> int:
    """Cancel unpaid bookings that have held seats past the hold window."""
    if hold_minutes <= 0:
        return 0
    cutoff = datetime.now() - timedelta(minutes=hold_minutes)
    released = 0
    movie_map = {movie.get("id"): movie for movie in data.get("movies", [])}
    for booking in data.get("bookings", []):
        if (
            booking.get("payment_status") == "pending"
            and booking.get("verification_status") == "pending"
            and (_parse_ts(booking.get("booking_time", "")) or datetime.now()) < cutoff
        ):
            booking["verification_status"] = "cancelled"
            booking["cancelled_at"] = _now()
            booking["cancellation_reason"] = "Payment not completed in time"
            movie = movie_map.get(booking.get("movie_id"))
            if movie:
                movie["available_seats"] = int(movie.get("available_seats", 0)) + int(
                    booking.get("quantity", 0)
                )
            released += 1
    return released


def sold_seats_for(movie_id: int) -> int:
    total = 0
    for booking in db_find("bookings", movie_id=movie_id):
        if booking.get("verification_status") in {"cancelled", "rejected"}:
            continue
        total += int(booking.get("quantity", 0) or 0)
    return total


# --------------------------------------------------------------------------- #
# Upload helpers
# --------------------------------------------------------------------------- #
def _sniff_image(stream, extension: str) -> bool:
    head = stream.read(32)
    stream.seek(0)
    if not head:
        return False
    if extension in {"jpg", "jpeg"}:
        return head.startswith(b"\xff\xd8\xff")
    if extension == "png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if extension == "gif":
        return head.startswith((b"GIF87a", b"GIF89a"))
    if extension == "webp":
        return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    return False


def save_poster_upload(file_storage) -> str | None:
    """Validate and store an uploaded poster, returning its public URL."""
    if not file_storage or not file_storage.filename:
        return None
    extension = file_storage.filename.rsplit(".", 1)[-1].lower()
    if extension not in ALLOWED_IMAGE_EXTS:
        raise ValueError("Poster must be a PNG, JPG, WEBP or GIF image.")
    if not _sniff_image(file_storage.stream, extension):
        raise ValueError("That file does not look like a valid image.")
    file_storage.stream.seek(0, os.SEEK_END)
    size = file_storage.stream.tell()
    file_storage.stream.seek(0)
    if size > MAX_UPLOAD_BYTES:
        raise ValueError("Poster must be 5 MB or smaller.")
    upload_folder = current_app.config["UPLOAD_FOLDER"]
    os.makedirs(upload_folder, exist_ok=True)
    filename = f"poster_{uuid.uuid4().hex}.{extension}"
    file_storage.save(os.path.join(upload_folder, filename))
    return url_for("uploaded_poster", filename=filename)



# --------------------------------------------------------------------------- #
# Seed data
# --------------------------------------------------------------------------- #
SAMPLE_MOVIES = [
    {
        "title": "Dune: Part Two", "genre": "Sci-Fi", "duration": "2h 46m",
        "description": "Paul Atreides unites with Chani and the Fremen while on a path of revenge.",
        "director": "Denis Villeneuve", "cast": "Timothée Chalamet, Zendaya, Rebecca Ferguson",
        "poster_url": "https://image.tmdb.org/t/p/w500/8b8R8l88Qje9dn9OE8PY05Nxl1X.jpg",
        "trailer_url": "https://www.youtube.com/watch?v=Way9Dexny3w", "rating": 8.5,
        "release_date": "2024-03-01", "ticket_price": 15.0, "available_seats": 120,
        "status": "published",
    },
    {
        "title": "Oppenheimer", "genre": "Drama", "duration": "3h 0m",
        "description": "The story of J. Robert Oppenheimer and his role in the development of the atomic bomb.",
        "director": "Christopher Nolan", "cast": "Cillian Murphy, Emily Blunt, Matt Damon",
        "poster_url": "https://image.tmdb.org/t/p/w500/8Gxv8gSFCU0XGDykEGv7zR1n2ua.jpg",
        "trailer_url": "https://www.youtube.com/watch?v=uYPbbksJxIg", "rating": 8.9,
        "release_date": "2023-07-21", "ticket_price": 12.0, "available_seats": 80,
        "status": "published",
    },
    {
        "title": "Gladiator II", "genre": "Action", "duration": "2h 28m",
        "description": "After years as a slave, Lucius is forced to enter the Colosseum.",
        "director": "Ridley Scott", "cast": "Paul Mescal, Pedro Pascal, Denzel Washington",
        "poster_url": "https://image.tmdb.org/t/p/w500/2cxhvwyEwRlysAmRH4iodkvo0z5.jpg",
        "trailer_url": "https://www.youtube.com/watch?v=jadVVWFPKp0", "rating": 7.2,
        "release_date": "2024-11-22", "ticket_price": 14.0, "available_seats": 95,
        "status": "published",
    },
    {
        "title": "Alien: Romulus", "genre": "Horror", "duration": "1h 59m",
        "description": "Young colonizers face the most terrifying life form in the universe.",
        "director": "Fede Álvarez", "cast": "Cailee Spaeny, David Jonsson, Archie Renaux",
        "poster_url": "https://image.tmdb.org/t/p/w500/b33nnKl1GSFbao4l3fZDDqsMx0F.jpg",
        "trailer_url": "https://www.youtube.com/watch?v=x821B8dSsBs", "rating": 7.4,
        "release_date": "2024-08-16", "ticket_price": 13.0, "available_seats": 110,
        "status": "published",
    },
    {
        "title": "Inside Out 2", "genre": "Animation", "duration": "1h 40m",
        "description": "Riley is a teenager and Joy must navigate a new set of complex emotions.",
        "director": "Kelsey Mann", "cast": "Amy Poehler, Maya Hawke, Kensington Tallman",
        "poster_url": "https://image.tmdb.org/t/p/w500/vpnVM9B6NMmQpWeZvzLvDESb2QY.jpg",
        "trailer_url": "https://www.youtube.com/watch?v=LEjhY15eCx0", "rating": 7.8,
        "release_date": "2024-06-14", "ticket_price": 10.0, "available_seats": 150,
        "status": "published",
    },
    {
        "title": "Deadpool & Wolverine", "genre": "Action", "duration": "2h 7m",
        "description": "Deadpool is recruited by the TVA to fix a dying timeline with the help of Wolverine.",
        "director": "Shawn Levy", "cast": "Ryan Reynolds, Hugh Jackman, Emma Corrin",
        "poster_url": "https://image.tmdb.org/t/p/w500/8cdWjvZQUExUUTzyp4t6EDMubfO.jpg",
        "trailer_url": "https://www.youtube.com/watch?v=73_1biulkYk", "rating": 7.9,
        "release_date": "2024-07-26", "ticket_price": 16.0, "available_seats": 130,
        "status": "published",
    },
]


def _build_user(full_name: str, username: str, email: str, password: str,
                *, is_admin: bool = False, phone: str = "") -> dict:
    return {
        "full_name": full_name,
        "username": username,
        "email": email.lower(),
        "phone": phone,
        "password_hash": generate_password_hash(password),
        "is_admin": is_admin,
        "is_blocked": False,
        "created_at": _now(),
    }


def ensure_database(store: JsonStore, *, admin_username: str, admin_password: str,
                    admin_email: str, seed_demo: bool) -> None:
    """Create the data file and guarantee an administrator exists."""
    created = not os.path.exists(store.path)
    with store.transaction() as data:
        if created or (seed_demo and not data["movies"]):
            for movie in SAMPLE_MOVIES:
                record = dict(movie)
                record["id"] = _next_id(data["movies"])
                record["created_at"] = _now()
                data["movies"].append(record)
            if not data["coupons"]:
                data["coupons"].append({
                    "id": 1, "code": "WELCOME20", "discount_type": "percent",
                    "discount_value": 20, "max_uses": 100, "used_count": 0,
                    "is_active": True, "created_at": _now(),
                })
        if not any(u.get("username") == admin_username for u in data["users"]):
            admin = _build_user(
                "Administrator", admin_username, admin_email, admin_password, is_admin=True
            )
            admin["id"] = _next_id(data["users"])
            data["users"].append(admin)


# --------------------------------------------------------------------------- #
# App factory
# --------------------------------------------------------------------------- #
def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=False)
    app.config.update(
        SECRET_KEY=load_secret_key(),
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
        SESSION_LIFETIME_DAYS=parse_int(
            os.environ.get("SESSION_LIFETIME_DAYS"), default=30, minimum=1, maximum=3650
        ),
        REMEMBER_LIFETIME_DAYS=parse_int(
            os.environ.get("REMEMBER_LIFETIME_DAYS"), default=365, minimum=1, maximum=3650
        ),
        SESSION_REFRESH_EACH_REQUEST=True,
        SESSION_COOKIE_NAME="chaddinox_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=False,  # decided per request by SchemeAwareSessionInterface
        MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES + 64 * 1024,
        UPLOAD_FOLDER=UPLOAD_FOLDER,
        MAX_TICKETS_PER_BOOKING=parse_int(
            os.environ.get("MAX_TICKETS_PER_BOOKING"), default=MAX_TICKETS_PER_BOOKING, minimum=1, maximum=100
        ),
        DATABASE_PATH=os.environ.get("DATABASE_PATH", DEFAULT_DB_PATH),
        CSRF_ENABLED=True,
        PENDING_HOLD_MINUTES=parse_int(os.environ.get("PENDING_HOLD_MINUTES"), default=30, minimum=0),
        ALLOW_DEMO_PAYMENTS=_env_bool("ALLOW_DEMO_PAYMENTS", True),
        AUTO_CONFIRM_TICKETS=_env_bool("AUTO_CONFIRM_TICKETS", True),
        ADMIN_USERNAME=os.environ.get("ADMIN_USERNAME", "admin"),
        ADMIN_EMAIL=os.environ.get("ADMIN_EMAIL", "admin@chaddinox.com"),
        ADMIN_PASSWORD=os.environ.get("ADMIN_PASSWORD", "Admin@1234"),
        SEED_DEMO_DATA=_env_bool("SEED_DEMO_DATA", True),
        AUTO_INIT_DB=True,
    )
    if test_config:
        app.config.update(test_config)

    if _env_bool("TRUST_PROXY_HEADERS", False):
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    app.session_interface = SchemeAwareSessionInterface()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    store = JsonStore(app.config["DATABASE_PATH"])
    app.extensions["chaddinox_store"] = store

    if app.config["AUTO_INIT_DB"]:
        ensure_database(
            store,
            admin_username=app.config["ADMIN_USERNAME"],
            admin_password=app.config["ADMIN_PASSWORD"],
            admin_email=app.config["ADMIN_EMAIL"],
            seed_demo=app.config["SEED_DEMO_DATA"],
        )
        if app.config["AUTO_CONFIRM_TICKETS"]:
            with app.app_context():
                confirmed = auto_confirm_paid_bookings()
            if confirmed:
                app.logger.info("Auto-confirmed %s previously paid ticket(s).", confirmed)

    try:
        startup_settings = store.read().get("settings", {})
        startup_token = bool(startup_settings.get("cfb_token"))
        startup_sandbox = bool(startup_settings.get("cfb_sandbox", not startup_token))
        app.logger.info(
            "Payment mode: %s%s",
            "CFB sandbox" if startup_sandbox else "live CFB gateway",
            "" if not startup_token else " (token configured)",
        )
    except StorageError:
        pass

    if not os.environ.get("SECRET_KEY"):
        app.logger.warning(
            "SECRET_KEY is not set; using the persisted key in %s. "
            "Set SECRET_KEY explicitly in production.",
            SECRET_KEY_FILE,
        )

    # -- request lifecycle ------------------------------------------------- #
    @app.before_request
    def _before_request():
        if app.config["CSRF_ENABLED"] and request.method in UNSAFE_METHODS:
            verify_csrf()

    @app.after_request
    def _security_headers(response):
        nonce = g.get("csp_nonce")
        script_src = "'self'" + (f" 'nonce-{nonce}'" if nonce else "")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if response.mimetype == "text/html":
            response.headers["Cache-Control"] = "no-store, max-age=0"
            response.headers["Vary"] = "Cookie"
        if "session" in request.cookies:
            response.delete_cookie(
                "session",
                path=app.config.get("SESSION_COOKIE_PATH", "/"),
                domain=app.config.get("SESSION_COOKIE_DOMAIN"),
                secure=False,
                httponly=True,
                samesite=app.config.get("SESSION_COOKIE_SAMESITE"),
            )
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            f"script-src {script_src}; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https:; "
            "connect-src 'self'; "
            "font-src 'self'; object-src 'none'; base-uri 'self'; "
            "form-action 'self'; frame-ancestors 'none'",
        )
        response.headers.setdefault(
            "Permissions-Policy", "geolocation=(), microphone=(), camera=()"
        )
        if request.is_secure:
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response

    app.jinja_env.globals.update(
        current_user=current_user,
        csrf_token=csrf_token,
        csp_nonce=csp_nonce,
        now=datetime.now,
        app_version=APP_VERSION,
    )

    @app.template_filter("brad")
    def brad(value):
        try:
            return f"{float(value):,.2f}"
        except (TypeError, ValueError):
            return "0.00"

    register_routes(app)
    register_user_routes(app)
    register_admin_routes(app)
    register_error_handlers(app)
    register_cli(app)
    return app


# --------------------------------------------------------------------------- #
# Authentication and public routes
# --------------------------------------------------------------------------- #
_DUMMY_HASH = generate_password_hash("not-a-real-password")


def register_routes(app: Flask) -> None:
    @app.route("/signup", methods=["GET", "POST"])
    @rate_limit("signup", 10, 900)
    def signup():
        if current_user():
            return redirect(url_for("dashboard"))

        form = {}
        if request.method == "POST":
            form = request.form
            full_name = (request.form.get("full_name") or "").strip()
            username = (request.form.get("username") or "").strip()
            email = (request.form.get("email") or "").strip().lower()
            phone = (request.form.get("phone") or "").strip()
            password = request.form.get("password") or ""
            confirm = request.form.get("confirm_password") or ""

            errors = []
            if not 2 <= len(full_name) <= 80:
                errors.append("Please enter your full name (2–80 characters).")
            if not USERNAME_RE.match(username):
                errors.append("Username must be 3–30 characters: letters, numbers, dot, dash or underscore.")
            if not EMAIL_RE.match(email) or len(email) > 120:
                errors.append("Please enter a valid email address.")
            if phone and not PHONE_RE.match(phone):
                errors.append("Please enter a valid phone number.")
            if not 8 <= len(password) <= 128:
                errors.append("Password must be between 8 and 128 characters.")
            if password != confirm:
                errors.append("Passwords do not match.")

            if not errors:
                users = db_all("users")
                if any(u.get("username", "").lower() == username.lower() for u in users):
                    errors.append("That username is already taken.")
                if any(u.get("email", "").lower() == email for u in users):
                    errors.append("That email is already registered.")

            if errors:
                for message in errors:
                    flash(message, "danger")
                return render_template("signup.html", form=form), 400

            user_id = db_insert(
                "users",
                _build_user(full_name, username, email, password, phone=phone),
            )
            start_session(db_find_one("users", id=user_id), permanent=True)
            flash(f"Welcome to Chaddinox, {full_name}! 🎬", "success")
            return redirect(url_for("dashboard"))

        return render_template("signup.html", form=form)

    @app.route("/login", methods=["GET", "POST"])
    @rate_limit("login", 10, 900)
    def login():
        existing = current_user()
        if existing:
            return redirect(url_for("admin_dashboard") if existing.get("is_admin") else url_for("dashboard"))

        form = {}
        if request.method == "POST":
            form = request.form
            identifier = (request.form.get("identifier") or "").strip().lower()
            password = request.form.get("password") or ""
            remember = request.form.get("remember")

            user = next(
                (
                    row
                    for row in db_all("users")
                    if row.get("username", "").lower() == identifier
                    or row.get("email", "").lower() == identifier
                ),
                None,
            )
            valid = False
            if user is None:
                check_password_hash(_DUMMY_HASH, password)  # equalise timing
            else:
                valid = check_password_hash(user.get("password_hash", ""), password)

            if not valid or user is None:
                app.logger.info("Failed login for %r from %s", identifier, client_ip())
                flash("Invalid username/email or password.", "danger")
                return render_template("login.html", form=form), 401
            if user.get("is_blocked"):
                flash("Your account has been blocked. Please contact support.", "danger")
                return render_template("login.html", form=form), 403

            # Preserve the CSRF token from the form submission across session clear/regenerate
            # to prevent 400 "session expired" errors after admin login with "remember me"
            old_csrf = session.get("_csrf_token")
            start_session(user, permanent=bool(remember))
            # Restore the original CSRF token so subsequent requests don't fail verification
            if old_csrf:
                session["_csrf_token"] = old_csrf
            flash(f"Welcome back, {user['full_name']}!", "success")
            next_url = request.args.get("next")
            if next_url and is_safe_url(next_url):
                return redirect(next_url)
            return redirect(url_for("admin_dashboard") if user.get("is_admin") else url_for("dashboard"))

        return render_template("login.html", form=form)

    @app.post("/logout")
    def logout():
        session.clear()
        flash("You have been logged out.", "info")
        return redirect(url_for("home"))

    # -- public pages ------------------------------------------------------ #
    @app.route("/")
    def home():
        search = (request.args.get("q") or "").strip()
        genre_filter = (request.args.get("genre") or "").strip()
        published = [m for m in db_all("movies") if m.get("status") == "published"]

        if search:
            term = search.lower()
            published = [
                m for m in published
                if term in str(m.get("title", "")).lower()
                or term in str(m.get("genre", "")).lower()
                or term in str(m.get("director", "")).lower()
            ]
        if genre_filter:
            published = [m for m in published if m.get("genre") == genre_filter]

        published_sorted = sorted(published, key=lambda m: m.get("created_at", ""), reverse=True)
        featured = published_sorted[:3]
        trending = sorted(published, key=lambda m: float(m.get("rating", 0) or 0), reverse=True)[:6]
        today = datetime.now().strftime("%Y-%m-%d")
        upcoming = sorted(
            [m for m in published if (m.get("release_date") or "") > today],
            key=lambda m: m.get("release_date", ""),
        )[:4]
        genres = sorted({m.get("genre") for m in published if m.get("genre")})

        return render_template(
            "home.html",
            all_movies=published_sorted,
            featured=featured,
            trending=trending,
            upcoming=upcoming,
            genres=genres,
            search=search,
            genre_filter=genre_filter,
        )

    @app.get("/movie/<int:movie_id>")
    def movie_details(movie_id: int):
        movie = db_find_one("movies", id=movie_id)
        if not movie or movie.get("status") != "published":
            abort(404)
        return render_template("movie_details.html", movie=movie)

    @app.route("/contact", methods=["GET", "POST"])
    @rate_limit("contact", 5, 900)
    def contact():
        form = {}
        if request.method == "POST":
            form = request.form
            name = (request.form.get("name") or "").strip()
            email = (request.form.get("email") or "").strip().lower()
            subject = (request.form.get("subject") or "").strip()
            message = (request.form.get("message") or "").strip()
            errors = []
            if not 2 <= len(name) <= 80:
                errors.append("Please enter your name (2–80 characters).")
            if not EMAIL_RE.match(email):
                errors.append("Please enter a valid email address.")
            if not subject:
                errors.append("Please choose a subject.")
            if not 10 <= len(message) <= 2000:
                errors.append("Message must be between 10 and 2000 characters.")
            if errors:
                for item in errors:
                    flash(item, "danger")
                return render_template("contact.html", form=form), 400

            db_insert("messages", {
                "name": name,
                "email": email,
                "subject": subject,
                "message": message,
                "status": "new",
                "user_id": session.get("user_id"),
            })
            flash("Thanks! Your message has been sent — we will reply within 24 hours.", "success")
            return redirect(url_for("contact"))

        return render_template("contact.html", form=form)

    @app.get("/uploads/posters/<filename>")
    def uploaded_poster(filename: str):
        if not re.fullmatch(r"poster_[0-9a-f]{32}\.(png|jpg|jpeg|webp|gif)", filename):
            abort(404)
        return send_from_directory(current_app.config["UPLOAD_FOLDER"], filename, max_age=604800)

    @app.get("/healthz")
    def healthz():
        db_all("users")
        return jsonify(
            {
                "status": "ok",
                "version": APP_VERSION,
                "auto_confirm_tickets": app.config["AUTO_CONFIRM_TICKETS"],
                "session_lifetime_days": app.config["SESSION_LIFETIME_DAYS"],
                "remember_lifetime_days": app.config["REMEMBER_LIFETIME_DAYS"],
                "secret_key_source": "env" if os.environ.get("SECRET_KEY") else "file",
                "session_cookie_name": app.config["SESSION_COOKIE_NAME"],
                "session_cookie_received": bool(
                    request.cookies.get(app.config["SESSION_COOKIE_NAME"])
                ),
            }
        )


# --------------------------------------------------------------------------- #
# User routes
# --------------------------------------------------------------------------- #
class BookingRejected(Exception):
    """A booking request failed a business rule; the transaction is rolled back."""


def _cfb_base(settings: dict) -> str:
    base = (settings.get("cfb_base_url") or "https://cfb.com").strip().rstrip("/")
    if not is_http_url(base):
        raise ValueError("CFB base URL must be a valid http(s) URL.")
    return base


def cfb_initiate_payment(settings: dict, amount: float, session_key: str) -> dict:
    base = _cfb_base(settings)
    response = requests.get(
        f"{base}/api/pay/initiate",
        params={
            "token": settings.get("cfb_token", ""),
            "requiredamount": f"{float(amount):.2f}",
            "session_key": session_key,
            "final_url": url_for("payment_done", _external=True),
        },
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("CFB returned an invalid payment response.")
    payment_url = payload.get("payment_url") or payload.get("url")
    if not isinstance(payment_url, str) or not is_http_url(payment_url):
        raise ValueError("CFB did not return a valid payment URL.")
    return {"payment_url": payment_url, "raw": payload}


def cfb_verify_payment(settings: dict, session_key: str, txn: str | None = None) -> dict:
    base = _cfb_base(settings)
    params = {"token": settings.get("cfb_token", ""), "session_key": session_key}
    if txn:
        params["txn"] = txn
    response = requests.get(f"{base}/api/pay/verify", params=params, timeout=15)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("CFB returned an invalid verification response.")
    return payload


def verify_cfb_result(booking: dict, result: dict) -> tuple[bool, str]:
    """Validate a CFB verify response against the stored booking."""
    if result.get("status") != "paid":
        return False, f"provider status is {result.get('status')!r}"
    returned_key = str(result.get("session_key") or "").strip()
    if returned_key != str(booking.get("payment_session_key") or ""):
        return False, "session key does not match"
    try:
        paid_amount = round(float(result.get("amount")), 2)
        expected = round(float(booking.get("total_amount") or 0), 2)
    except (TypeError, ValueError):
        return False, "invalid amount in provider response"
    if abs(paid_amount - expected) > 0.01:
        return False, f"amount mismatch ({paid_amount} != {expected})"
    return True, ""


def verify_cfb_signature(raw_body: bytes) -> bool:
    """Validate an optional HMAC webhook signature; CFB callbacks also use verify."""
    secret = (db_settings().get("cfb_webhook_secret") or "").strip()
    if not secret:
        return True
    supplied = (request.headers.get("X-CFB-Signature") or "").strip()
    if not supplied:
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, supplied)


def make_qr_svg(data: str) -> bytes:
    image = qrcode.make(
        data,
        image_factory=qrcode.image.svg.SvgPathImage,
        box_size=10,
        border=4,
    )
    buffer = io.BytesIO()
    image.save(buffer)
    return buffer.getvalue()


def ensure_bill_for_booking(booking_id: int) -> dict | None:
    """Create exactly one bill for a paid booking, or return the existing one."""
    with get_store().transaction() as data:
        booking = next((b for b in data["bookings"] if b.get("id") == booking_id), None)
        if not booking or booking.get("payment_status") != "paid":
            return None
        for bill in data["bills"]:
            if bill.get("booking_id") == booking["id"]:
                return dict(bill)

        settings = data["settings"]
        movie = next(
            (m for m in data["movies"] if m.get("id") == booking.get("movie_id")), {}
        )
        prefix = re.sub(r"[^A-Z0-9-]", "", (settings.get("bill_prefix") or "INV").upper())[:10] or "INV"
        counter = int(settings.get("invoice_counter", 0) or 0)
        existing_numbers = {b.get("bill_number") for b in data["bills"]}
        while True:
            counter += 1
            bill_number = f"{prefix}-{datetime.now().year}-{counter:06d}"
            if bill_number not in existing_numbers:
                break
        settings["invoice_counter"] = counter

        total = round(float(booking.get("total_amount") or 0), 2)
        subtotal = round(float(booking.get("subtotal") or total), 2)
        discount = round(float(booking.get("discount_amount") or 0), 2)
        rate = max(0.0, float(settings.get("tax_rate") or 0))
        tax_amount = round(total * rate / (100 + rate), 2) if rate else 0.0
        taxable = round(total - tax_amount, 2)
        quantity = int(booking.get("quantity") or 1)
        unit_price = round(subtotal / quantity, 2) if quantity else subtotal

        bill = {
            "bill_number": bill_number,
            "bill_token": secrets.token_urlsafe(24),
            "booking_id": booking["id"],
            "booking_code": booking.get("booking_id"),
            "user_id": booking.get("user_id"),
            "customer_name": booking.get("customer_name"),
            "customer_contact": booking.get("contact_number"),
            "movie_title": movie.get("title", "Cinema tickets"),
            "items": [
                {
                    "description": f"{movie.get('title', 'Cinema tickets')} — admission",
                    "quantity": quantity,
                    "unit_price": unit_price,
                    "line_total": subtotal,
                }
            ],
            "subtotal": subtotal,
            "discount_amount": discount,
            "coupon_code": booking.get("coupon_code", ""),
            "tax_rate": rate,
            "tax_amount": tax_amount,
            "taxable_amount": taxable,
            "total_amount": total,
            "currency": settings.get("currency", "BRAD"),
            "payment_method": booking.get("payment_method") or "CFB",
            "payment_status": "paid",
            "txn": booking.get("payment_txn", ""),
            "ref": booking.get("payment_ref", ""),
            "paid_at": booking.get("payment_paid_at") or booking.get("booking_time"),
            "business": {
                "name": settings.get("business_name", "Chaddinox Cinema"),
                "address": settings.get("business_address", ""),
                "phone": settings.get("business_phone", ""),
                "email": settings.get("business_email", ""),
                "tax_id": settings.get("business_tax_id", ""),
            },
            "footer": settings.get("bill_footer", "Thank you for choosing Chaddinox."),
            "created_at": _now(),
        }
        bill["id"] = _next_id(data["bills"])
        data["bills"].append(bill)
        return dict(bill)


def bill_pdf_bytes(bill: dict, paper: str = "a4", verify_url: str = "") -> bytes:
    sizes = {
        "a4": (210.0, 297.0),
        "a5": (148.0, 210.0),
        "58": (58.0, 200.0),
        "80": (80.0, 200.0),
    }
    width, height = sizes.get(paper, sizes["a4"])
    margin = 3.0 if paper in {"58", "80"} else 8.0
    base_size = 7 if paper in {"58", "80"} else 9
    pdf = FPDF(unit="mm", format=(width, height))
    pdf.set_auto_page_break(auto=True, margin=margin)
    pdf.add_page()
    pdf.set_margins(margin, margin, margin)
    pdf.set_text_color(0, 0, 0)
    pdf.set_draw_color(0, 0, 0)
    pdf.set_fill_color(255, 255, 255)

    def safe(value) -> str:
        return str(value).encode("latin-1", "replace").decode("latin-1")

    def text(value: str, size: int = base_size, height_mm: float = 4.2, align: str = "L") -> None:
        pdf.set_font("Helvetica", "B", size)
        pdf.multi_cell(
            0,
            height_mm,
            safe(value),
            border=0,
            align=align,
            new_x="LMARGIN",
            new_y="NEXT",
        )

    def row(label: str, value: str, size: int | None = None) -> None:
        size = size or base_size
        pdf.set_font("Helvetica", "B", size)
        pdf.cell(0, 4.4, safe(f"{label}: {value}"), border=0, new_x="LMARGIN", new_y="NEXT")

    business = bill.get("business") or {}
    text(business.get("name", "Chaddinox Cinema"), base_size + 4, 6, "C")
    for key in ("address", "phone", "email", "tax_id"):
        if business.get(key):
            text(business[key], base_size - 1, 3.8, "C")
    pdf.ln(1)
    pdf.set_font("Helvetica", "B", base_size + 2)
    pdf.cell(0, 5, "INVOICE", border=0, align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(1)

    row("Bill No", bill.get("bill_number", ""))
    row("Date", str(bill.get("paid_at", ""))[:16])
    row("Txn", bill.get("txn") or bill.get("ref") or "-")
    row("Customer", bill.get("customer_name", ""))
    if bill.get("customer_contact"):
        row("Contact", bill["customer_contact"])
    row("Booking", bill.get("booking_code", ""))
    pdf.ln(1)

    pdf.set_font("Helvetica", "B", base_size)
    pdf.cell(0, 4, "-" * (34 if paper in {"58", "80"} else 64), border=0, new_x="LMARGIN", new_y="NEXT")
    for item in bill.get("items", []):
        text(item.get("description", ""), base_size, 3.8)
        pdf.set_font("Helvetica", "B", base_size)
        pdf.cell(
            0,
            3.8,
            f"{item.get('quantity')} x {float(item.get('unit_price', 0)):.2f} = "
            f"{float(item.get('line_total', 0)):.2f}",
            border=0,
            new_x="LMARGIN",
            new_y="NEXT",
        )
    pdf.set_font("Helvetica", "B", base_size)
    pdf.cell(0, 4, "-" * (34 if paper in {"58", "80"} else 64), border=0, new_x="LMARGIN", new_y="NEXT")

    def total_row(label: str, value: str, size: int | None = None) -> None:
        size = size or base_size
        pdf.set_font("Helvetica", "B", size)
        pdf.cell(width - (margin * 2) - 26, 4.4, safe(label), border=0, align="R")
        pdf.cell(26, 4.4, safe(value), border=0, align="R", new_x="LMARGIN", new_y="NEXT")

    currency = bill.get("currency", "BRAD")
    total_row("Subtotal", f"{float(bill.get('subtotal', 0)):.2f} {currency}")
    if float(bill.get("discount_amount") or 0) > 0:
        total_row("Discount", f"-{float(bill['discount_amount']):.2f} {currency}")
    if float(bill.get("tax_amount") or 0) > 0:
        total_row(
            f"Tax ({float(bill.get('tax_rate', 0)):.1f}% incl.)",
            f"{float(bill['tax_amount']):.2f} {currency}",
        )
    total_row("TOTAL PAID", f"{float(bill.get('total_amount', 0)):.2f} {currency}", base_size + 1)
    pdf.ln(1)
    row("Payment", bill.get("payment_method", "CFB"))
    row("Status", str(bill.get("payment_status", "paid")).upper())
    if verify_url:
        qr_size = 20.0 if paper in {"58", "80"} else 26.0
        qr = qrcode.make(verify_url).get_image().convert("RGB")
        qr_buffer = io.BytesIO()
        qr.save(qr_buffer, format="PNG")
        qr_buffer.seek(0)
        pdf.ln(2)
        pdf.image(qr_buffer, x=(width - qr_size) / 2, w=qr_size)
        pdf.ln(1)
        text("Scan to verify this paid bill.", base_size - 1, 3.4, "C")
        text(verify_url, max(base_size - 2, 5), 3.0, "C")
        pdf.ln(1)
    pdf.ln(2)
    text(bill.get("footer", "Thank you for choosing Chaddinox."), base_size - 1, 3.8, "C")
    return bytes(pdf.output())


def register_user_routes(app: Flask) -> None:
    @app.get("/dashboard")
    @login_required
    def dashboard():
        user = current_user()
        bookings = sorted(
            db_find("bookings", user_id=user["id"]),
            key=lambda b: b.get("booking_time", ""),
            reverse=True,
        )
        movie_map = {movie["id"]: movie for movie in db_all("movies")}
        recent = []
        for booking in bookings[:5]:
            movie = movie_map.get(booking.get("movie_id"))
            if not movie:
                continue
            recent.append({
                **booking,
                "title": movie.get("title", ""),
                "poster_url": movie.get("poster_url", ""),
                "genre": movie.get("genre", ""),
            })
        total_spent = sum(
            float(b.get("total_amount", 0) or 0)
            for b in bookings
            if b.get("payment_status") == "paid"
        )
        movies = sorted(
            [m for m in movie_map.values() if m.get("status") == "published"],
            key=lambda m: float(m.get("rating", 0) or 0),
            reverse=True,
        )[:6]
        return render_template(
            "dashboard.html",
            user=user,
            bookings=recent,
            total_bookings=len(bookings),
            total_spent=total_spent,
            movies=movies,
        )

    @app.route("/book/<int:movie_id>", methods=["GET", "POST"])
    @login_required
    @rate_limit("booking", 30, 600)
    def book_ticket(movie_id: int):
        movie = db_find_one("movies", id=movie_id)
        if not movie or movie.get("status") != "published":
            abort(404)
        user = current_user()

        if request.method == "GET":
            if int(movie.get("available_seats", 0) or 0) <= 0:
                flash("This movie is sold out.", "warning")
                return redirect(url_for("movie_details", movie_id=movie_id))
            return render_template(
                "book_ticket.html",
                movie=movie,
                user=user,
                form={},
                form_token=issue_form_token("booking"),
                max_tickets=app.config["MAX_TICKETS_PER_BOOKING"],
            )

        if not consume_form_token("booking", request.form.get("form_token", "")):
            flash("That booking was already submitted. Check My Tickets.", "warning")
            return redirect(url_for("my_tickets"))

        customer_name = (request.form.get("customer_name") or "").strip()
        contact_number = (request.form.get("contact_number") or "").strip()
        max_tickets = app.config["MAX_TICKETS_PER_BOOKING"]
        quantity = parse_int(
            request.form.get("quantity"), minimum=1, maximum=max_tickets
        )
        coupon_code = (request.form.get("coupon_code") or "").strip().upper()

        errors = []
        if not 2 <= len(customer_name) <= 80:
            errors.append("Please enter the customer name (2–80 characters).")
        if not PHONE_RE.match(contact_number):
            errors.append("Please enter a valid contact number.")
        if quantity is None:
            errors.append(f"Choose between 1 and {max_tickets} tickets.")
        if coupon_code and not COUPON_RE.match(coupon_code):
            errors.append("That coupon code is not valid.")
        if errors:
            for message in errors:
                flash(message, "danger")
            return (
                render_template(
                    "book_ticket.html",
                    movie=movie,
                    user=user,
                    form=request.form,
                    form_token=issue_form_token("booking"),
                    max_tickets=app.config["MAX_TICKETS_PER_BOOKING"],
                ),
                400,
            )

        hold_minutes = app.config["PENDING_HOLD_MINUTES"]
        booking = None
        try:
            with get_store().transaction() as data:
                release_expired_holds(data, hold_minutes)
                live_movie = next((m for m in data["movies"] if m.get("id") == movie_id), None)
                if not live_movie or live_movie.get("status") != "published":
                    raise BookingRejected("This movie is no longer available.")
                seats = int(live_movie.get("available_seats", 0) or 0)
                if quantity > seats:
                    raise BookingRejected(f"Only {seats} seat(s) remain for this movie.")

                subtotal = round(float(live_movie.get("ticket_price", 0) or 0) * quantity, 2)
                discount = 0.0
                applied_coupon = None
                if coupon_code:
                    applied_coupon = next(
                        (
                            c for c in data["coupons"]
                            if c.get("code") == coupon_code and c.get("is_active")
                        ),
                        None,
                    )
                    if not applied_coupon:
                        raise BookingRejected("Invalid or inactive coupon code.")
                    max_uses = int(applied_coupon.get("max_uses", 0) or 0)
                    if max_uses > 0 and int(applied_coupon.get("used_count", 0) or 0) >= max_uses:
                        raise BookingRejected("This coupon has reached its usage limit.")
                    _, discount = apply_coupon_discount(applied_coupon, subtotal)

                total = max(0.0, round(subtotal - discount, 2))
                session_key = str(uuid.uuid4())
                now = _now()
                record = {
                    "booking_id": generate_booking_id(),
                    "verification_code": generate_verification_code(),
                    "user_id": user["id"],
                    "movie_id": movie_id,
                    "customer_name": customer_name,
                    "contact_number": contact_number,
                    "quantity": quantity,
                    "subtotal": subtotal,
                    "discount_amount": discount,
                    "coupon_code": coupon_code if applied_coupon else "",
                    "total_amount": total,
                    "booking_time": now,
                    "created_at": now,
                    "verification_status": "pending",
                    "payment_status": "paid" if total <= 0 else "pending",
                    "payment_session_key": session_key,
                }
                if record["payment_status"] == "paid" and app.config["AUTO_CONFIRM_TICKETS"]:
                    record.update(
                        verification_status="verified", verified_at=now, verified_by="auto"
                    )
                record["id"] = _next_id(data["bookings"])
                live_movie["available_seats"] = seats - quantity
                if applied_coupon:
                    applied_coupon["used_count"] = int(applied_coupon.get("used_count", 0) or 0) + 1
                data["bookings"].append(record)
                booking = dict(record)
        except BookingRejected as exc:
            flash(str(exc), "danger")
            return (
                render_template(
                    "book_ticket.html",
                    movie=movie,
                    user=user,
                    form=request.form,
                    form_token=issue_form_token("booking"),
                    max_tickets=app.config["MAX_TICKETS_PER_BOOKING"],
                ),
                400,
            )

        session["last_booking_id"] = booking["booking_id"]

        if booking["payment_status"] == "paid":
            ensure_bill_for_booking(booking["id"])
            flash("🎉 Booking confirmed! Your ticket and bill are ready.", "success")
            return redirect(url_for("ticket_confirmation", booking_id=booking["booking_id"]))

        settings = db_settings()
        if settings.get("cfb_token") and not settings.get(
            "cfb_sandbox", not settings.get("cfb_token")
        ):
            try:
                result = cfb_initiate_payment(
                    settings, booking["total_amount"], booking["payment_session_key"]
                )
            except (requests.RequestException, ValueError) as exc:
                app.logger.warning("CFB initiate failed for %s: %s", booking["booking_id"], exc)
                flash("We could not reach the payment provider. Please try paying again.", "warning")
                return redirect(url_for("pay_page", booking_id=booking["booking_id"]))
            db_update(
                "bookings",
                booking["id"],
                payment_url=result["payment_url"],
                payment_requested_at=_now(),
                payment_provider="cfb",
            )
            return redirect(url_for("payment_qr", booking_id=booking["booking_id"]))

        return redirect(url_for("pay_page", booking_id=booking["booking_id"]))

    def _owned_booking(booking_id: str):
        user = current_user()
        booking = db_find_one("bookings", booking_id=booking_id)
        if not booking:
            abort(404)
        if booking.get("user_id") != user["id"] and not user.get("is_admin"):
            abort(403)
        return booking

    @app.get("/pay/<booking_id>")
    @login_required
    def pay_page(booking_id: str):
        booking = _owned_booking(booking_id)
        if booking.get("user_id") != current_user()["id"]:
            abort(403)
        if booking.get("payment_status") == "paid":
            return redirect(url_for("ticket_confirmation", booking_id=booking_id))
        if booking.get("verification_status") in {"cancelled", "rejected"}:
            flash("This booking was cancelled and can no longer be paid.", "warning")
            return redirect(url_for("my_tickets"))

        movie = db_find_one("movies", id=booking.get("movie_id")) or {}
        settings = db_settings()
        has_token = bool(settings.get("cfb_token"))
        sandbox_enabled = bool(
            settings.get("cfb_sandbox", not has_token)
        ) and app.config["ALLOW_DEMO_PAYMENTS"]
        return render_template(
            "pay.html",
            booking={
                **booking,
                "title": movie.get("title", ""),
                "ticket_price": movie.get("ticket_price", 0),
            },
            cfb_configured=has_token and not sandbox_enabled,
            sandbox_enabled=sandbox_enabled,
        )

    @app.post("/pay/<booking_id>/start")
    @login_required
    def payment_start(booking_id: str):
        booking = _owned_booking(booking_id)
        if booking.get("user_id") != current_user()["id"]:
            abort(403)
        if booking.get("payment_status") == "paid":
            return redirect(url_for("ticket_confirmation", booking_id=booking_id))

        settings = db_settings()
        has_token = bool(settings.get("cfb_token"))
        if settings.get("cfb_sandbox", not has_token) and app.config["ALLOW_DEMO_PAYMENTS"]:
            return redirect(url_for("cfb_checkout", booking_id=booking_id))
        if not has_token:
            flash("Payments are not configured yet. Ask an administrator to set up CFB.", "warning")
            return redirect(url_for("pay_page", booking_id=booking_id))
        try:
            result = cfb_initiate_payment(
                settings, booking["total_amount"], booking["payment_session_key"]
            )
            db_update(
                "bookings",
                booking["id"],
                payment_url=result["payment_url"],
                payment_requested_at=_now(),
                payment_provider="cfb",
            )
        except (requests.RequestException, ValueError) as exc:
            app.logger.warning(
                "CFB initiate failed for %s at %s: %s",
                booking_id,
                settings.get("cfb_base_url"),
                exc,
            )
            if app.config["ALLOW_DEMO_PAYMENTS"]:
                flash(
                    "The CFB gateway could not be reached, so the sandbox payment page was opened instead.",
                    "warning",
                )
                return redirect(url_for("cfb_checkout", booking_id=booking_id))
            flash(
                "The CFB gateway could not be reached. Please try again shortly or contact the cinema.",
                "danger",
            )
            return redirect(url_for("pay_page", booking_id=booking_id))
        return redirect(url_for("payment_qr", booking_id=booking_id))

    @app.route("/pay/<booking_id>/cfb", methods=["GET", "POST"])
    @login_required
    def cfb_checkout(booking_id: str):
        booking = _owned_booking(booking_id)
        if booking.get("user_id") != current_user()["id"]:
            abort(403)
        if booking.get("payment_status") == "paid":
            return redirect(url_for("ticket_confirmation", booking_id=booking_id))
        if booking.get("verification_status") in {"cancelled", "rejected"}:
            flash("This booking was cancelled and can no longer be paid.", "warning")
            return redirect(url_for("my_tickets"))

        settings = db_settings()
        has_token = bool(settings.get("cfb_token"))
        if not app.config["ALLOW_DEMO_PAYMENTS"]:
            flash("Sandbox payments are disabled. Use the live gateway or contact the cinema.", "warning")
            return redirect(url_for("pay_page", booking_id=booking_id))

        movie = db_find_one("movies", id=booking.get("movie_id")) or {}
        context = {
            "booking": {**booking, "title": movie.get("title", "")},
            "form": request.form,
        }
        if request.method == "POST":
            verify_csrf()
            name = (request.form.get("cardholder") or "").strip()
            number = re.sub(r"\D", "", request.form.get("card_number") or "")
            expiry = (request.form.get("expiry") or "").strip()
            cvc = re.sub(r"\D", "", request.form.get("cvc") or "")

            errors = []
            if not 2 <= len(name) <= 60:
                errors.append("Enter the cardholder name.")
            if not 15 <= len(number) <= 16 or not luhn_valid(number):
                errors.append("Enter a valid test card number (for example 4242 4242 4242 4242).")
            match = re.fullmatch(r"(0[1-9]|1[0-2])\s*/\s*(\d{2})", expiry)
            if not match:
                errors.append("Use MM/YY for the expiry date.")
            else:
                month, year = int(match.group(1)), 2000 + int(match.group(2))
                now = datetime.now()
                if (year, month) < (now.year, now.month):
                    errors.append("That card has expired.")
            if not re.fullmatch(r"\d{3,4}", cvc):
                errors.append("Enter the 3 or 4 digit CVC.")

            if errors:
                for message in errors:
                    flash(message, "danger")
                return render_template("pay_sandbox.html", **context), 400

            db_update(
                "bookings",
                booking["id"],
                payment_method="Sandbox",
                payment_paid_at=_now(),
                payment_txn=f"SANDBOX-{booking['booking_id']}",
            )
            mark_booking_paid(booking["id"])
            bill = ensure_bill_for_booking(booking["id"])
            flash("Sandbox payment approved. Your ticket and bill are ready.", "success")
            if bill:
                return redirect(url_for("bill_view", bill_number=bill["bill_number"]))
            return redirect(url_for("ticket_confirmation", booking_id=booking_id))

        return render_template("pay_sandbox.html", **context)

    @app.route("/payment/done", methods=["GET", "POST"])
    def payment_done():
        payload = request.get_json(silent=True) or request.form or request.args
        status = (payload.get("status") or "").strip().lower()
        session_key = (payload.get("session_key") or "").strip()
        txn = (payload.get("txn") or "").strip()
        wants_json = (
            request.is_json
            or request.path.startswith("/api/")
            or request.accept_mimetypes.best == "application/json"
        )
        if not verify_cfb_signature(request.get_data()):
            app.logger.warning("CFB callback rejected: bad signature")
            if wants_json:
                return jsonify(status="error", message="invalid signature"), 400
            abort(400)
        if not session_key:
            if wants_json:
                return jsonify(status="error", message="missing session_key"), 400
            abort(400)

        booking = next(
            (b for b in db_all("bookings") if b.get("payment_session_key") == session_key),
            None,
        )
        if not booking:
            app.logger.warning("CFB callback for unknown session %s", session_key)
            if wants_json:
                return jsonify(status="error", message="unknown session"), 404
            abort(404)

        if booking.get("payment_status") == "paid":
            bill = ensure_bill_for_booking(booking["id"])
            if wants_json:
                return jsonify(
                    status="ok",
                    already_paid=True,
                    bill_number=bill["bill_number"] if bill else None,
                )
            if current_user() and current_user()["id"] == booking["user_id"]:
                return redirect(
                    url_for("bill_view", bill_number=bill["bill_number"])
                    if bill
                    else url_for("ticket_confirmation", booking_id=booking["booking_id"])
                )
            return render_template(
                "payment_result.html",
                booking=booking,
                bill=bill,
                status="paid",
                verify_url=url_for("bill_verify", token=bill["bill_token"], _external=True)
                if bill
                else "",
            )

        if status != "success":
            final_status = status if status in {"failed", "cancelled", "expired"} else "failed"
            updates = {"payment_status": final_status, "payment_error": status or "unknown"}
            if final_status in {"cancelled", "expired"}:
                updates["verification_status"] = "cancelled"
            db_update("bookings", booking["id"], **updates)
            app.logger.info("CFB payment %s for %s", final_status, booking["booking_id"])
            if wants_json:
                return jsonify(status=final_status)
            flash("Payment was not completed. You can try again from My Tickets.", "danger")
            if current_user() and current_user()["id"] == booking["user_id"]:
                return redirect(url_for("pay_page", booking_id=booking["booking_id"]))
            return render_template("payment_result.html", booking=booking, bill=None, status=final_status)

        settings = db_settings()
        if settings.get("cfb_token"):
            try:
                result = cfb_verify_payment(settings, session_key, txn or None)
            except (requests.RequestException, ValueError) as exc:
                app.logger.warning("CFB verify failed for %s: %s", booking["booking_id"], exc)
                if wants_json:
                    return jsonify(status="error", message="verification unavailable"), 502
                flash("We could not verify that payment yet. Please try again in a moment.", "warning")
                return redirect(url_for("pay_page", booking_id=booking["booking_id"]))
            ok, reason = verify_cfb_result(booking, result)
            if not ok:
                app.logger.warning(
                    "CFB verification rejected for %s: %s (%s)",
                    booking["booking_id"],
                    reason,
                    result,
                )
                if wants_json:
                    return jsonify(status="error", message="verification failed"), 400
                flash("We could not verify that payment. Please contact support with your booking ID.", "danger")
                return redirect(url_for("pay_page", booking_id=booking["booking_id"]))
            txn = result.get("txn") or txn
            ref = result.get("ref")
            paid_at = result.get("paid_at") or _now()
            amount = result.get("amount", booking["total_amount"])
        elif app.config["ALLOW_DEMO_PAYMENTS"]:
            txn = txn or f"DEMO-{booking['booking_id']}"
            ref = None
            paid_at = _now()
            amount = booking["total_amount"]
        else:
            if wants_json:
                return jsonify(status="error", message="payments not configured"), 503
            flash("Payments are not configured. Please contact the cinema.", "danger")
            return redirect(url_for("pay_page", booking_id=booking["booking_id"]))

        db_update(
            "bookings",
            booking["id"],
            payment_method="CFB",
            payment_txn=txn,
            payment_ref=ref,
            payment_paid_at=paid_at,
            payment_amount=amount,
        )
        mark_booking_paid(booking["id"])
        bill = ensure_bill_for_booking(booking["id"])
        app.logger.info(
            "CFB payment verified for %s (txn %s, ref %s)", booking["booking_id"], txn, ref
        )
        if wants_json:
            return jsonify(
                status="ok",
                paid=True,
                bill_number=bill["bill_number"] if bill else None,
            )
        flash("Payment verified. Your ticket and bill are ready.", "success")
        if current_user() and current_user()["id"] == booking["user_id"]:
            if bill:
                return redirect(url_for("bill_view", bill_number=bill["bill_number"]))
            return redirect(url_for("ticket_confirmation", booking_id=booking["booking_id"]))
        return render_template(
            "payment_result.html",
            booking=booking,
            bill=bill,
            status="paid",
            verify_url=url_for("bill_verify", token=bill["bill_token"], _external=True) if bill else "",
        )

    @app.get("/pay/<booking_id>/qr")
    @login_required
    def payment_qr(booking_id: str):
        booking = _owned_booking(booking_id)
        if booking.get("user_id") != current_user()["id"]:
            abort(403)
        if booking.get("payment_status") == "paid":
            bill = ensure_bill_for_booking(booking["id"])
            if bill:
                return redirect(url_for("bill_view", bill_number=bill["bill_number"]))
            return redirect(url_for("ticket_confirmation", booking_id=booking_id))

        settings = db_settings()
        has_token = bool(settings.get("cfb_token"))
        sandbox = bool(settings.get("cfb_sandbox", not has_token))
        if sandbox and app.config["ALLOW_DEMO_PAYMENTS"]:
            return redirect(url_for("cfb_checkout", booking_id=booking_id))
        payment_url = booking.get("payment_url")
        if not is_http_url(payment_url or "") and has_token:
            try:
                result = cfb_initiate_payment(
                    settings, booking["total_amount"], booking["payment_session_key"]
                )
            except (requests.RequestException, ValueError) as exc:
                app.logger.warning("CFB initiate failed for %s: %s", booking_id, exc)
                flash("Could not create a payment link. Please try again.", "danger")
                return redirect(url_for("pay_page", booking_id=booking_id))
            payment_url = result["payment_url"]
            db_update(
                "bookings",
                booking["id"],
                payment_url=payment_url,
                payment_requested_at=_now(),
                payment_provider="cfb",
            )
        if not is_http_url(payment_url or ""):
            flash("No payment link is available. Please start the payment again.", "warning")
            return redirect(url_for("pay_page", booking_id=booking_id))
        movie = db_find_one("movies", id=booking.get("movie_id")) or {}
        return render_template(
            "payment_qr.html",
            booking={**booking, "title": movie.get("title", "")},
            payment_url=payment_url,
            sandbox=False,
        )

    @app.get("/pay/<booking_id>/qr.svg")
    @login_required
    def payment_qr_image(booking_id: str):
        booking = _owned_booking(booking_id)
        payment_url = booking.get("payment_url") or ""
        if not is_http_url(payment_url):
            abort(404)
        return Response(
            make_qr_svg(payment_url),
            mimetype="image/svg+xml",
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @app.get("/pay/<booking_id>/status")
    @login_required
    def payment_status(booking_id: str):
        booking = _owned_booking(booking_id)
        if booking.get("user_id") != current_user()["id"]:
            abort(403)
        if booking.get("payment_status") == "paid":
            bill = ensure_bill_for_booking(booking["id"])
            return jsonify(
                status="paid",
                redirect=url_for("bill_view", bill_number=bill["bill_number"])
                if bill
                else url_for("ticket_confirmation", booking_id=booking_id),
            )
        settings = db_settings()
        if settings.get("cfb_token") and not settings.get("cfb_sandbox", False):
            try:
                result = cfb_verify_payment(
                    settings, booking["payment_session_key"], booking.get("payment_txn") or None
                )
            except (requests.RequestException, ValueError) as exc:
                app.logger.warning("CFB status check failed for %s: %s", booking_id, exc)
                return jsonify(status=booking.get("payment_status", "pending"), error="verify_unavailable")
            ok, reason = verify_cfb_result(booking, result)
            if ok:
                db_update(
                    "bookings",
                    booking["id"],
                    payment_method="CFB",
                    payment_txn=result.get("txn", ""),
                    payment_ref=result.get("ref"),
                    payment_paid_at=result.get("paid_at") or _now(),
                    payment_amount=result.get("amount"),
                )
                mark_booking_paid(booking["id"])
                bill = ensure_bill_for_booking(booking["id"])
                return jsonify(
                    status="paid",
                    redirect=url_for("bill_view", bill_number=bill["bill_number"])
                    if bill
                    else url_for("ticket_confirmation", booking_id=booking_id),
                )
            if reason:
                app.logger.info("CFB status %s for %s: %s", result.get("status"), booking_id, reason)
            return jsonify(status=result.get("status", "pending"))
        return jsonify(status=booking.get("payment_status", "pending"))

    @app.get("/bills")
    @login_required
    def bills_list():
        user = current_user()
        bills = sorted(
            db_find("bills", user_id=user["id"]),
            key=lambda b: b.get("created_at", ""),
            reverse=True,
        )
        return render_template("bills.html", bills=bills, admin_view=False)

    @app.get("/admin/bills")
    @admin_required
    def admin_bills():
        bills = sorted(db_all("bills"), key=lambda b: b.get("created_at", ""), reverse=True)
        return render_template("admin/bills.html", bills=bills)

    def _visible_bill(bill_number: str) -> dict:
        bill = db_find_one("bills", bill_number=bill_number)
        if not bill:
            abort(404)
        user = current_user()
        if bill.get("user_id") != user["id"] and not user.get("is_admin"):
            abort(404)
        return bill

    @app.get("/bill/<bill_number>")
    @login_required
    def bill_view(bill_number: str):
        bill = _visible_bill(bill_number)
        paper = request.args.get("paper", "a4")
        if paper not in {"a4", "a5", "58", "80"}:
            paper = "a4"
        return render_template(
            "bill.html",
            bill=bill,
            paper=paper,
            verify_url=url_for("bill_verify", token=bill["bill_token"], _external=True),
        )

    @app.get("/bill/<bill_number>.pdf")
    @login_required
    def bill_pdf(bill_number: str):
        bill = _visible_bill(bill_number)
        paper = request.args.get("paper", "a4")
        if paper not in {"a4", "a5", "58", "80"}:
            paper = "a4"
        data = bill_pdf_bytes(
            bill,
            paper,
            url_for("bill_verify", token=bill["bill_token"], _external=True),
        )
        return send_file(
            io.BytesIO(data),
            mimetype="application/pdf",
            as_attachment=True,
            download_name=f"{bill_number}-{paper}.pdf",
        )

    @app.get("/bill/verify/<token>")
    def bill_verify(token: str):
        bill = next((b for b in db_all("bills") if b.get("bill_token") == token), None)
        if not bill:
            abort(404)
        return render_template("bill_verify.html", bill=bill)

    @app.get("/bill/verify/<token>/qr.svg")
    def bill_verify_qr(token: str):
        bill = next((b for b in db_all("bills") if b.get("bill_token") == token), None)
        if not bill:
            abort(404)
        return Response(
            make_qr_svg(url_for("bill_verify", token=token, _external=True)),
            mimetype="image/svg+xml",
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @app.get("/ticket/<booking_id>")
    @login_required
    def ticket_confirmation(booking_id: str):
        booking = _owned_booking(booking_id)
        movie = db_find_one("movies", id=booking.get("movie_id")) or {}
        bill = next(
            (b for b in db_all("bills") if b.get("booking_id") == booking["id"]), None
        )
        return render_template(
            "ticket_confirmation.html",
            bill=bill,
            booking={
                **booking,
                "title": movie.get("title", "Deleted movie"),
                "genre": movie.get("genre", ""),
                "duration": movie.get("duration", ""),
                "poster_url": movie.get("poster_url", ""),
                "director": movie.get("director", ""),
            },
        )

    @app.get("/my-tickets")
    @login_required
    def my_tickets():
        user = current_user()
        with get_store().transaction() as data:
            release_expired_holds(data, app.config["PENDING_HOLD_MINUTES"])

        search = (request.args.get("q") or "").strip()
        movie_map = {movie["id"]: movie for movie in db_all("movies")}
        rows = sorted(
            db_find("bookings", user_id=user["id"]),
            key=lambda b: b.get("booking_time", ""),
            reverse=True,
        )
        enriched = []
        for booking in rows:
            movie = movie_map.get(booking.get("movie_id"))
            if not movie:
                continue
            row = {
                **booking,
                "title": movie.get("title", ""),
                "poster_url": movie.get("poster_url", ""),
                "genre": movie.get("genre", ""),
                "duration": movie.get("duration", ""),
            }
            if search:
                term = search.lower()
                haystack = " ".join(
                    str(row.get(key, ""))
                    for key in ("booking_id", "title", "verification_code", "coupon_code")
                ).lower()
                if term not in haystack:
                    continue
            enriched.append(row)
        return render_template("my_tickets.html", bookings=enriched, search=search)

    @app.post("/cancel-ticket/<booking_id>")
    @login_required
    def cancel_ticket(booking_id: str):
        user = current_user()
        cancelled = False
        refund_due = False
        with get_store().transaction() as data:
            booking = next(
                (
                    b for b in data["bookings"]
                    if b.get("booking_id") == booking_id and b.get("user_id") == user["id"]
                ),
                None,
            )
            if not booking:
                abort(404)
            if booking.get("verification_status") not in {"pending", "verified"}:
                flash("Used, cancelled or rejected tickets cannot be cancelled.", "warning")
                return redirect(url_for("my_tickets"))
            booking["verification_status"] = "cancelled"
            booking["cancelled_at"] = _now()
            refund_due = booking.get("payment_status") == "paid"
            movie = next(
                (m for m in data["movies"] if m.get("id") == booking.get("movie_id")), None
            )
            if movie:
                movie["available_seats"] = int(movie.get("available_seats", 0) or 0) + int(
                    booking.get("quantity", 0) or 0
                )
            cancelled = True

        if cancelled:
            flash("Ticket cancelled successfully.", "info")
            if refund_due:
                flash("Your payment is marked for refund by the cinema team.", "warning")
        return redirect(url_for("my_tickets"))

    @app.route("/profile", methods=["GET", "POST"])
    @login_required
    def profile():
        user = current_user()
        if request.method == "POST":
            full_name = (request.form.get("full_name") or "").strip()
            phone = (request.form.get("phone") or "").strip()
            current_pw = request.form.get("current_password") or ""
            new_pw = request.form.get("new_password") or ""
            confirm_pw = request.form.get("confirm_new_password") or ""

            errors = []
            if not 2 <= len(full_name) <= 80:
                errors.append("Please enter your full name (2–80 characters).")
            if phone and not PHONE_RE.match(phone):
                errors.append("Please enter a valid phone number.")
            if not check_password_hash(user.get("password_hash", ""), current_pw):
                errors.append("Current password is incorrect.")
            if new_pw:
                if not 8 <= len(new_pw) <= 128:
                    errors.append("New password must be between 8 and 128 characters.")
                if new_pw != confirm_pw:
                    errors.append("New passwords do not match.")

            if errors:
                for message in errors:
                    flash(message, "danger")
                return render_template("profile.html", user=user), 400

            updates = {"full_name": full_name, "phone": phone}
            if new_pw:
                updates["password_hash"] = generate_password_hash(new_pw)
            db_update("users", user["id"], **updates)
            g.pop("current_user", None)
            flash("Profile updated successfully.", "success")
            return redirect(url_for("profile"))

        return render_template("profile.html", user=user)

    @app.post("/api/validate-coupon")
    @login_required
    @rate_limit("coupon", 30, 600)
    def api_validate_coupon():
        payload = request.get_json(silent=True) or {}
        code = str(payload.get("code", "")).strip().upper()
        subtotal = parse_float(payload.get("subtotal"), minimum=0, maximum=10_000_000)
        if subtotal is None:
            return jsonify({"valid": False, "error": "Invalid order total."}), 400
        coupon, error = validate_coupon(code)
        if error:
            return jsonify({"valid": False, "error": error})
        final, discount = apply_coupon_discount(coupon, subtotal)
        return jsonify({
            "valid": True,
            "code": coupon["code"],
            "discount_type": coupon["discount_type"],
            "discount_value": coupon["discount_value"],
            "discount_amount": discount,
            "final_total": final,
            "is_free": final == 0,
        })


# --------------------------------------------------------------------------- #
# Admin routes
# --------------------------------------------------------------------------- #
def _movie_form_values(form, existing: dict | None = None) -> tuple[dict, list[str]]:
    existing = existing or {}
    values = {
        "title": (form.get("title") or "").strip(),
        "genre": (form.get("genre") or "").strip(),
        "duration": (form.get("duration") or "").strip(),
        "description": (form.get("description") or "").strip(),
        "director": (form.get("director") or "").strip(),
        "cast": (form.get("cast") or "").strip(),
        "poster_url": (form.get("poster_url") or "").strip(),
        "trailer_url": (form.get("trailer_url") or "").strip(),
        "release_date": (form.get("release_date") or "").strip(),
        "status": form.get("status") or "published",
    }
    errors = []
    if not 1 <= len(values["title"]) <= 120:
        errors.append("Title is required (max 120 characters).")
    if not 1 <= len(values["genre"]) <= 40:
        errors.append("Genre is required (max 40 characters).")
    if len(values["description"]) > 3000:
        errors.append("Description is too long (max 3000 characters).")
    if values["status"] not in MOVIE_STATUSES:
        errors.append("Status must be published or hidden.")
    if values["release_date"]:
        try:
            datetime.strptime(values["release_date"], "%Y-%m-%d")
        except ValueError:
            errors.append("Release date must be a valid date.")
    for field in ("poster_url", "trailer_url"):
        if values[field] and not is_http_url(values[field]):
            errors.append(f"{field.replace('_', ' ').title()} must be a valid http(s) URL.")

    def numeric(field, parser, fallback, label, minimum, maximum):
        raw = form.get(field)
        if raw is None or str(raw).strip() == "":
            return fallback
        parsed = parser(raw, minimum=minimum, maximum=maximum)
        if parsed is None:
            errors.append(label)
            return fallback
        return parsed

    values["rating"] = numeric(
        "rating", parse_float, existing.get("rating", 0), "Rating must be between 0 and 10.", 0, 10
    )
    values["ticket_price"] = numeric(
        "ticket_price", parse_float, existing.get("ticket_price", 0),
        "Ticket price must be zero or more.", 0, 1_000_000,
    )
    values["available_seats"] = numeric(
        "available_seats", parse_int, existing.get("available_seats", 100),
        "Available seats must be a whole number.", 0, 100_000,
    )
    return values, errors


def register_admin_routes(app: Flask) -> None:
    @app.get("/admin/")
    @admin_required
    def admin_dashboard():
        users = db_all("users")
        movies = db_all("movies")
        bookings = db_all("bookings")
        non_admin = [u for u in users if not u.get("is_admin")]
        paid = [b for b in bookings if b.get("payment_status") == "paid"]
        stats = {
            "total_users": len(non_admin),
            "total_movies": len(movies),
            "total_bookings": len(bookings),
            "verified": len([b for b in bookings if b.get("verification_status") == "verified"]),
            "revenue": sum(float(b.get("total_amount", 0) or 0) for b in paid),
            "pending": len([b for b in bookings if b.get("verification_status") == "pending"]),
        }
        user_map = {u["id"]: u for u in users}
        movie_map = {m["id"]: m for m in movies}
        recent_bookings = []
        for booking in sorted(bookings, key=lambda b: b.get("booking_time", ""), reverse=True)[:10]:
            user = user_map.get(booking.get("user_id"), {})
            movie = movie_map.get(booking.get("movie_id"), {})
            recent_bookings.append({
                **booking,
                "title": movie.get("title", "Deleted movie"),
                "username": user.get("username", "deleted"),
            })

        genre_counter: dict[str, int] = {}
        for booking in bookings:
            genre = movie_map.get(booking.get("movie_id"), {}).get("genre", "Other")
            genre_counter[genre] = genre_counter.get(genre, 0) + 1
        genre_stats = [
            {"genre": genre, "cnt": count}
            for genre, count in sorted(genre_counter.items(), key=lambda item: -item[1])
        ]

        cutoff = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
        daily_map: dict[str, dict] = {}
        for booking in bookings:
            day = str(booking.get("booking_time", ""))[:10]
            if day >= cutoff:
                entry = daily_map.setdefault(day, {"day": day, "cnt": 0, "rev": 0.0})
                entry["cnt"] += 1
                entry["rev"] += float(booking.get("total_amount", 0) or 0)
        daily_stats = sorted(daily_map.values(), key=lambda item: item["day"])

        return render_template(
            "admin/dashboard.html",
            stats=stats,
            recent_bookings=recent_bookings,
            genre_stats=genre_stats,
            daily_stats=daily_stats,
        )

    @app.get("/admin/movies")
    @admin_required
    def admin_movies():
        search = (request.args.get("q") or "").strip()
        movies = (
            db_find_like("movies", search, ["title", "genre", "director"])
            if search
            else sorted(db_all("movies"), key=lambda m: m.get("created_at", ""), reverse=True)
        )
        return render_template("admin/movies.html", movies=movies, search=search)

    @app.route("/admin/movies/add", methods=["GET", "POST"])
    @admin_required
    def admin_add_movie():
        if request.method == "POST":
            values, errors = _movie_form_values(request.form)
            try:
                uploaded_url = save_poster_upload(request.files.get("poster_file"))
            except ValueError as exc:
                uploaded_url = None
                errors.append(str(exc))
            if uploaded_url:
                values["poster_url"] = uploaded_url

            if errors:
                for message in errors:
                    flash(message, "danger")
                return render_template("admin/add_movie.html", form=request.form), 400

            values["created_at"] = _now()
            db_insert("movies", values)
            flash(f"Movie '{values['title']}' added.", "success")
            return redirect(url_for("admin_movies"))
        return render_template("admin/add_movie.html", form={})

    @app.route("/admin/movies/edit/<int:movie_id>", methods=["GET", "POST"])
    @admin_required
    def admin_edit_movie(movie_id: int):
        movie = db_find_one("movies", id=movie_id)
        if not movie:
            abort(404)
        if request.method == "POST":
            values, errors = _movie_form_values(request.form, existing=movie)
            try:
                uploaded_url = save_poster_upload(request.files.get("poster_file"))
            except ValueError as exc:
                uploaded_url = None
                errors.append(str(exc))
            if uploaded_url:
                values["poster_url"] = uploaded_url
            elif not values["poster_url"]:
                values["poster_url"] = movie.get("poster_url", "")

            sold = sold_seats_for(movie_id)
            if values["available_seats"] is not None and values["available_seats"] < sold:
                errors.append(f"Available seats cannot be lower than the {sold} seat(s) already sold.")

            if errors:
                for message in errors:
                    flash(message, "danger")
                return render_template("admin/edit_movie.html", movie={**movie, **values}), 400

            db_update("movies", movie_id, **values)
            flash("Movie updated.", "success")
            return redirect(url_for("admin_movies"))
        return render_template("admin/edit_movie.html", movie=movie)

    @app.post("/admin/movies/delete/<int:movie_id>")
    @admin_required
    def admin_delete_movie(movie_id: int):
        movie = db_find_one("movies", id=movie_id)
        if not movie:
            abort(404)
        if db_find("bookings", movie_id=movie_id):
            flash(
                "This movie has bookings and cannot be deleted. Hide it instead to keep customer records.",
                "warning",
            )
            return redirect(url_for("admin_movies"))
        db_delete("movies", movie_id)
        flash(f"Movie '{movie['title']}' deleted.", "info")
        return redirect(url_for("admin_movies"))

    @app.post("/admin/movies/toggle/<int:movie_id>")
    @admin_required
    def admin_toggle_movie(movie_id: int):
        movie = db_find_one("movies", id=movie_id)
        if not movie:
            abort(404)
        new_status = "hidden" if movie.get("status") == "published" else "published"
        db_update("movies", movie_id, status=new_status)
        flash(f"Movie {'hidden' if new_status == 'hidden' else 'published'}.", "info")
        return redirect(url_for("admin_movies"))

    @app.get("/admin/bookings")
    @admin_required
    def admin_bookings():
        search = (request.args.get("q") or "").strip()
        status_filter = (request.args.get("status") or "").strip()
        users = {u["id"]: u for u in db_all("users")}
        movies = {m["id"]: m for m in db_all("movies")}
        enriched = []
        for booking in sorted(db_all("bookings"), key=lambda b: b.get("booking_time", ""), reverse=True):
            if status_filter and booking.get("verification_status") != status_filter:
                continue
            user = users.get(booking.get("user_id"), {})
            movie = movies.get(booking.get("movie_id"), {})
            row = {
                **booking,
                "title": movie.get("title", "Deleted movie"),
                "username": user.get("username", "deleted"),
                "email": user.get("email", ""),
            }
            if search:
                term = search.lower()
                haystack = " ".join(
                    str(row.get(key, ""))
                    for key in ("booking_id", "verification_code", "title", "username", "customer_name")
                ).lower()
                if term not in haystack:
                    continue
            enriched.append(row)
        return render_template(
            "admin/bookings.html",
            bookings=enriched,
            search=search,
            status_filter=status_filter,
        )

    @app.route("/admin/verify-ticket", methods=["GET", "POST"])
    @admin_required
    def admin_verify_ticket():
        booking = None
        if request.method == "POST":
            code = (request.form.get("code") or "").strip().upper()
            action = request.form.get("action", "")
            found = next(
                (
                    b for b in db_all("bookings")
                    if b.get("booking_id") == code or b.get("verification_code") == code
                ),
                None,
            )
            if not found:
                flash("No booking found with that code.", "danger")
            else:
                if action in {"verify", "use", "reject"}:
                    status_map = {"verify": "verified", "use": "used", "reject": "rejected"}
                    target = status_map[action]
                    current = found.get("verification_status")
                    error = None
                    if action == "reject":
                        if current in {"used", "cancelled"}:
                            error = "Used or cancelled tickets cannot be rejected."
                    else:
                        if found.get("payment_status") != "paid":
                            error = "This booking has not been paid for."
                        elif current == "cancelled":
                            error = "Cancelled tickets cannot be verified."
                        elif current == "rejected":
                            error = "Rejected tickets cannot be verified."
                        elif action == "verify" and current != "pending":
                            error = f"This ticket is already {current}."
                        elif action == "use" and current not in {"pending", "verified"}:
                            error = f"This ticket is already {current}."
                    if error:
                        flash(error, "danger")
                    else:
                        db_update(
                            "bookings",
                            found["id"],
                            verification_status=target,
                            verified_at=_now(),
                            verified_by=current_user()["username"],
                        )
                        flash(f"Ticket marked as {target}.", "success")
                        found = db_find_one("bookings", id=found["id"])

                movie = db_find_one("movies", id=found.get("movie_id")) or {}
                user = db_find_one("users", id=found.get("user_id")) or {}
                booking = {
                    **found,
                    "title": movie.get("title", "Deleted movie"),
                    "genre": movie.get("genre", ""),
                    "duration": movie.get("duration", ""),
                    "full_name": user.get("full_name", "?"),
                    "email": user.get("email", ""),
                }
        return render_template("admin/verify_ticket.html", booking=booking)

    @app.get("/admin/users")
    @admin_required
    def admin_users():
        search = (request.args.get("q") or "").strip()
        users = [u for u in db_all("users") if not u.get("is_admin")]
        if search:
            term = search.lower()
            users = [
                u for u in users
                if any(term in str(u.get(field, "")).lower() for field in ("full_name", "username", "email"))
            ]
        users.sort(key=lambda u: u.get("created_at", ""), reverse=True)
        return render_template("admin/users.html", users=users, search=search)

    @app.post("/admin/users/block/<int:user_id>")
    @admin_required
    def admin_block_user(user_id: int):
        user = db_find_one("users", id=user_id)
        if not user or user.get("is_admin"):
            abort(404)
        new_blocked = not user.get("is_blocked", False)
        db_update("users", user_id, is_blocked=new_blocked)
        flash(f"User '{user['username']}' {'blocked' if new_blocked else 'unblocked'}.", "info")
        return redirect(url_for("admin_users"))

    @app.post("/admin/users/delete/<int:user_id>")
    @admin_required
    def admin_delete_user(user_id: int):
        user = db_find_one("users", id=user_id)
        if not user or user.get("is_admin"):
            abort(404)
        if db_find("bookings", user_id=user_id):
            flash(
                "This user has bookings and cannot be deleted. Block the account instead.",
                "warning",
            )
            return redirect(url_for("admin_users"))
        db_delete("users", user_id)
        flash(f"User '{user['username']}' deleted.", "info")
        return redirect(url_for("admin_users"))

    # -- coupons ----------------------------------------------------------- #
    @app.get("/admin/coupons")
    @admin_required
    def admin_coupons():
        search = (request.args.get("q") or "").strip()
        coupons = sorted(db_all("coupons"), key=lambda c: c.get("created_at", ""), reverse=True)
        if search:
            coupons = [c for c in coupons if search.lower() in str(c.get("code", "")).lower()]
        return render_template("admin/coupons.html", coupons=coupons, search=search)

    @app.route("/admin/coupons/add", methods=["GET", "POST"])
    @admin_required
    def admin_add_coupon():
        if request.method == "POST":
            code = (request.form.get("code") or "").strip().upper()
            discount_type = request.form.get("discount_type", "percent")
            discount_value = parse_float(request.form.get("discount_value"), minimum=0.01, maximum=1_000_000)
            max_uses = parse_int(request.form.get("max_uses"), default=0, minimum=0, maximum=1_000_000)

            errors = []
            if not COUPON_RE.match(code):
                errors.append("Coupon code must be 3–24 letters, numbers, dash or underscore.")
            if discount_type not in {"percent", "fixed"}:
                errors.append("Discount type must be percent or fixed.")
            if discount_value is None:
                errors.append("Discount value must be greater than zero.")
            elif discount_type == "percent" and discount_value > 100:
                errors.append("Percentage discount cannot exceed 100%.")
            if max_uses is None:
                errors.append("Maximum uses must be zero or more (0 = unlimited).")
            if not errors and db_find_one("coupons", code=code):
                errors.append(f"Coupon code '{code}' already exists.")

            if errors:
                for message in errors:
                    flash(message, "danger")
                return render_template("admin/add_coupon.html", form=request.form), 400

            db_insert("coupons", {
                "code": code,
                "discount_type": discount_type,
                "discount_value": discount_value,
                "max_uses": max_uses,
                "used_count": 0,
                "is_active": True,
            })
            flash(f"Coupon '{code}' created successfully.", "success")
            return redirect(url_for("admin_coupons"))
        return render_template("admin/add_coupon.html", form={})

    @app.post("/admin/coupons/toggle/<int:coupon_id>")
    @admin_required
    def admin_toggle_coupon(coupon_id: int):
        coupon = db_find_one("coupons", id=coupon_id)
        if not coupon:
            abort(404)
        new_state = not coupon.get("is_active", True)
        db_update("coupons", coupon_id, is_active=new_state)
        flash(f"Coupon '{coupon['code']}' {'activated' if new_state else 'deactivated'}.", "info")
        return redirect(url_for("admin_coupons"))

    @app.post("/admin/coupons/delete/<int:coupon_id>")
    @admin_required
    def admin_delete_coupon(coupon_id: int):
        coupon = db_find_one("coupons", id=coupon_id)
        if not coupon:
            abort(404)
        db_delete("coupons", coupon_id)
        flash(f"Coupon '{coupon['code']}' deleted.", "info")
        return redirect(url_for("admin_coupons"))

    # -- contact inbox ----------------------------------------------------- #
    @app.get("/admin/messages")
    @admin_required
    def admin_messages():
        messages = sorted(db_all("messages"), key=lambda m: m.get("created_at", ""), reverse=True)
        return render_template("admin/messages.html", messages=messages)

    @app.post("/admin/messages/<int:message_id>/toggle")
    @admin_required
    def admin_toggle_message(message_id: int):
        message = db_find_one("messages", id=message_id)
        if not message:
            abort(404)
        new_status = "new" if message.get("status") == "handled" else "handled"
        db_update("messages", message_id, status=new_status)
        flash(f"Message marked {new_status}.", "info")
        return redirect(url_for("admin_messages"))

    @app.post("/admin/messages/<int:message_id>/delete")
    @admin_required
    def admin_delete_message(message_id: int):
        message = db_find_one("messages", id=message_id)
        if not message:
            abort(404)
        db_delete("messages", message_id)
        flash("Message deleted.", "info")
        return redirect(url_for("admin_messages"))

    # -- settings ---------------------------------------------------------- #
    @app.route("/admin/settings", methods=["GET", "POST"])
    @admin_required
    def admin_settings():
        settings = db_settings()
        if request.method == "POST":
            base_url = (request.form.get("cfb_base_url") or "").strip() or "https://cfb.com"
            token = (request.form.get("cfb_token") or "").strip()
            clear_token = request.form.get("clear_token") == "on"
            mode = request.form.get("payment_mode", "sandbox")
            business_name = (request.form.get("business_name") or "").strip()
            business_address = (request.form.get("business_address") or "").strip()
            business_phone = (request.form.get("business_phone") or "").strip()
            business_email = (request.form.get("business_email") or "").strip()
            business_tax_id = (request.form.get("business_tax_id") or "").strip()
            bill_prefix = (request.form.get("bill_prefix") or "INV").strip().upper()
            bill_footer = (request.form.get("bill_footer") or "").strip()
            webhook_secret = (request.form.get("cfb_webhook_secret") or "").strip()
            clear_webhook = request.form.get("clear_webhook_secret") == "on"
            try:
                tax_rate = float(request.form.get("tax_rate") or 0)
            except ValueError:
                tax_rate = -1

            errors = []
            if not is_http_url(base_url):
                errors.append("CFB base URL must be a valid http(s) URL.")
            if mode not in {"sandbox", "gateway"}:
                errors.append("Choose a valid payment mode.")
            has_token_after = bool(token) or (bool(settings.get("cfb_token")) and not clear_token)
            if mode == "gateway" and not has_token_after:
                errors.append("A CFB token is required for live payments.")
            if not 2 <= len(business_name) <= 80:
                errors.append("Business name must be between 2 and 80 characters.")
            if business_email and not EMAIL_RE.match(business_email):
                errors.append("Business email is not valid.")
            if business_phone and not PHONE_RE.match(business_phone):
                errors.append("Business phone is not valid.")
            if not 0 <= tax_rate <= 100:
                errors.append("Tax rate must be between 0 and 100.")
            if not re.fullmatch(r"[A-Z0-9-]{2,10}", bill_prefix):
                errors.append("Bill prefix must be 2-10 letters, digits or hyphens.")
            if len(bill_footer) > 200:
                errors.append("Bill footer must be 200 characters or fewer.")
            if errors:
                for message in errors:
                    flash(message, "danger")
                return render_template(
                    "admin/settings.html",
                    settings={
                        **settings,
                        "cfb_base_url": base_url,
                        "has_token": bool(settings.get("cfb_token")),
                        "payment_mode": mode,
                        "business_name": business_name,
                        "business_address": business_address,
                        "business_phone": business_phone,
                        "business_email": business_email,
                        "business_tax_id": business_tax_id,
                        "tax_rate": tax_rate,
                        "bill_prefix": bill_prefix,
                        "bill_footer": bill_footer,
                    },
                ), 400

            updates = {
                "cfb_base_url": base_url,
                "cfb_sandbox": mode == "sandbox",
                "business_name": business_name,
                "business_address": business_address,
                "business_phone": business_phone,
                "business_email": business_email,
                "business_tax_id": business_tax_id,
                "tax_rate": tax_rate,
                "bill_prefix": bill_prefix,
                "bill_footer": bill_footer,
            }
            if clear_token:
                updates["cfb_token"] = ""
            elif token:
                updates["cfb_token"] = token
            if clear_webhook:
                updates["cfb_webhook_secret"] = ""
            elif webhook_secret:
                updates["cfb_webhook_secret"] = webhook_secret
            db_update_settings(**updates)
            flash("Settings saved successfully.", "success")
            if mode == "gateway":
                try:
                    probe = requests.get(base_url, timeout=5, allow_redirects=True)
                    if probe.status_code >= 400:
                        flash(
                            f"{base_url} responded HTTP {probe.status_code}. Live payments will fail until the gateway is reachable.",
                            "warning",
                        )
                except requests.RequestException as exc:
                    app.logger.warning("CFB gateway probe failed for %s: %s", base_url, exc)
                    flash(
                        "The gateway could not be reached. Live payments will fail until the URL is reachable.",
                        "warning",
                    )
            return redirect(url_for("admin_settings"))

        has_token = bool(settings.get("cfb_token"))
        return render_template(
            "admin/settings.html",
            settings={
                **settings,
                "cfb_base_url": settings.get("cfb_base_url", "https://cfb.com"),
                "has_token": has_token,
                "payment_mode": "sandbox"
                if settings.get("cfb_sandbox", not has_token)
                else "gateway",
            },
        )

    @app.post("/admin/settings/test")
    @admin_required
    def admin_settings_test():
        settings = db_settings()
        base = (settings.get("cfb_base_url") or "").strip()
        if not is_http_url(base):
            flash("Save a valid gateway URL first.", "danger")
            return redirect(url_for("admin_settings"))
        try:
            response = requests.get(base, timeout=8, allow_redirects=True)
        except requests.RequestException as exc:
            app.logger.warning("CFB gateway test failed for %s: %s", base, exc)
            flash("Gateway could not be reached. Check the URL and network.", "danger")
        else:
            if response.status_code >= 400:
                flash(
                    f"Gateway responded HTTP {response.status_code}. Live payments will fail.",
                    "warning",
                )
            else:
                flash(
                    f"Gateway responded HTTP {response.status_code}. The URL is reachable.",
                    "success",
                )
        return redirect(url_for("admin_settings"))


# --------------------------------------------------------------------------- #
# Error handlers
# --------------------------------------------------------------------------- #
def register_error_handlers(app: Flask) -> None:
    @app.errorhandler(CsrfError)
    def csrf_failed(error):
        wants_json = (
            request.is_json
            or request.path.startswith("/api/")
            or request.accept_mimetypes.best == "application/json"
        )
        if not request.cookies:
            message = (
                "Your browser did not send any cookie, so the session cannot be kept. "
                "Allow cookies for this site, open the app in a normal tab, and try again."
            )
            if wants_json:
                return jsonify(error="cookies_blocked", message=message), 400
            return render_template("errors/cookies.html", message=message), 400

        if wants_json:
            return jsonify(error="csrf_failed", message=str(error)), 400

        flash("Your session expired before the form was submitted. Please try again.", "warning")
        user = current_user()
        target = url_for("login")
        if user:
            target = url_for("admin_dashboard") if user.get("is_admin") else url_for("dashboard")
        next_url = request.args.get("next")
        if request.endpoint == "login":
            target = (
                url_for("login", next=next_url)
                if next_url and is_safe_url(next_url)
                else url_for("login")
            )
        elif request.referrer:
            parsed = urlparse(request.referrer)
            if parsed.netloc == request.host and parsed.path:
                target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        return redirect(target, code=303)

    @app.errorhandler(400)
    def bad_request(error):
        message = getattr(error, "description", "Bad request.")
        return render_template("errors/400.html", message=message), 400

    @app.errorhandler(403)
    def forbidden(_error):
        return render_template("errors/403.html"), 403

    @app.errorhandler(404)
    def not_found(_error):
        return render_template("errors/404.html"), 404

    @app.errorhandler(405)
    def method_not_allowed(_error):
        return render_template("errors/405.html"), 405

    @app.errorhandler(413)
    def payload_too_large(_error):
        return render_template("errors/413.html"), 413

    @app.errorhandler(500)
    def server_error(error):
        app.logger.exception("Unhandled error: %s", error)
        return render_template("errors/500.html"), 500


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def register_cli(app: Flask) -> None:
    import click

    @app.cli.command("init-db")
    def init_db_command():
        """Create the data file, administrator and demo catalogue."""
        ensure_database(
            get_store(),
            admin_username=app.config["ADMIN_USERNAME"],
            admin_password=app.config["ADMIN_PASSWORD"],
            admin_email=app.config["ADMIN_EMAIL"],
            seed_demo=True,
        )
        click.echo(f"Database ready at {app.config['DATABASE_PATH']}")

    @app.cli.command("create-admin")
    @click.option("--username", prompt=True)
    @click.option("--email", prompt=True)
    @click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
    @click.option("--name", default="Administrator")
    def create_admin_command(username, email, password, name):
        """Create or promote an administrator account."""
        if not USERNAME_RE.match(username):
            raise click.ClickException("Username must be 3–30 safe characters.")
        if not EMAIL_RE.match(email):
            raise click.ClickException("Enter a valid email address.")
        if len(password) < 8:
            raise click.ClickException("Password must be at least 8 characters.")
        existing = next(
            (u for u in db_all("users") if u.get("username", "").lower() == username.lower()),
            None,
        )
        if existing:
            db_update(
                "users",
                existing["id"],
                is_admin=True,
                password_hash=generate_password_hash(password),
                email=email.lower(),
            )
            click.echo(f"Updated administrator {username}.")
            return
        record = _build_user(name, username, email, password, is_admin=True)
        db_insert("users", record)
        click.echo(f"Created administrator {username}.")

    @app.cli.command("seed-demo")
    def seed_demo_command():
        """Seed the sample catalogue if it is empty."""
        ensure_database(
            get_store(),
            admin_username=app.config["ADMIN_USERNAME"],
            admin_password=app.config["ADMIN_PASSWORD"],
            admin_email=app.config["ADMIN_EMAIL"],
            seed_demo=True,
        )
        click.echo("Demo data ensured.")


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
app = create_app()


def _lan_ip() -> str:
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "5000"))
    debug = _env_bool("FLASK_DEBUG", False)
    print(f"Chaddinox is running:")
    print(f"  Local:   http://127.0.0.1:{port}")
    print(f"  Network: http://{_lan_ip()}:{port}  (open this from phones on the same Wi-Fi)")
    app.run(host=host, port=port, debug=debug)
