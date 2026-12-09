import io
import json
import os
import re
from html import unescape
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import app as application

from conftest import (
    booking_form,
    create_booking,
    get_csrf,
    login,
    login_admin,
    logout,
    read_db,
    signup,
    write_db,
)

CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


def test_public_pages_render(client):
    for path in ("/", "/login", "/signup", "/contact", "/movie/1"):
        response = client.get(path)
        assert response.status_code == 200, path
    assert client.get("/movie/9999").status_code == 404
    assert client.get("/healthz").get_json()["status"] == "ok"
    assert f"v{application.APP_VERSION}" in client.get("/").get_data(as_text=True)


def test_security_headers(client):
    response = client.get("/")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]


def test_csrf_required_for_posts(client):
    client.get("/login")  # establish a session cookie, then submit without the token
    response = client.post(
        "/login",
        data={"identifier": "admin", "password": "Admin@1234"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"session expired" in response.data.lower()
    assert client.get("/admin/").status_code == 302


def test_signup_validation_and_success(client):
    token = get_csrf(client, "/signup")
    weak = client.post(
        "/signup",
        data={
            "csrf_token": token,
            "full_name": "Alice",
            "username": "alice",
            "email": "alice@example.com",
            "password": "short",
            "confirm_password": "short",
        },
    )
    assert weak.status_code == 400

    token = get_csrf(client, "/signup")
    duplicate = client.post(
        "/signup",
        data={
            "csrf_token": token,
            "full_name": "Admin Clone",
            "username": "admin",
            "email": "clone@example.com",
            "password": "Password123",
            "confirm_password": "Password123",
        },
    )
    assert duplicate.status_code == 400

    response = signup(client)
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/dashboard")
    assert client.get("/dashboard").status_code == 200


def test_login_failures_and_safe_redirect(client):
    signup(client)
    logout(client)

    bad = login(client, "alice", "wrong-password")
    assert bad.status_code == 401

    token = get_csrf(client, "/login?next=//evil.example")
    response = client.post(
        "/login?next=//evil.example",
        data={"csrf_token": token, "identifier": "alice", "password": "Password123"},
    )
    assert response.status_code == 302
    assert "evil.example" not in response.headers["Location"]
    assert response.headers["Location"].endswith("/dashboard")

    logout(client)
    token = get_csrf(client, "/login?next=/my-tickets")
    response = client.post(
        "/login?next=/my-tickets",
        data={"csrf_token": token, "identifier": "alice", "password": "Password123"},
    )
    assert response.headers["Location"].endswith("/my-tickets")


def test_logout_requires_post(client):
    signup(client)
    assert client.get("/logout").status_code == 405
    response = logout(client)
    assert response.status_code == 302
    assert client.get("/dashboard").status_code == 302


def test_booking_payment_and_cancel_flow(app, client):
    signup(client)
    seats_before = read_db(app)["movies"][0]["available_seats"]

    response = create_booking(client, quantity=2, coupon="WELCOME20")
    assert response.status_code == 302
    location = response.headers["Location"]
    assert "/pay/CHX-" in location
    booking_id = location.rsplit("/", 1)[-1]

    data = read_db(app)
    booking = next(b for b in data["bookings"] if b["booking_id"] == booking_id)
    assert booking["quantity"] == 2
    assert booking["subtotal"] == 30.0
    assert booking["discount_amount"] == 6.0
    assert booking["total_amount"] == 24.0
    assert booking["payment_status"] == "pending"
    assert data["movies"][0]["available_seats"] == seats_before - 2
    assert data["coupons"][0]["used_count"] == 1

    pay_page = client.get(f"/pay/{booking_id}")
    assert pay_page.status_code == 200
    assert b"Open CFB Payment Page" in pay_page.data

    paid = client.post(
        f"/pay/{booking_id}/cfb",
        data={
            "csrf_token": get_csrf(client, f"/pay/{booking_id}/cfb"),
            "cardholder": "Alice Example",
            "card_number": "4242 4242 4242 4242",
            "expiry": "12/30",
            "cvc": "123",
        },
    )
    assert paid.status_code == 302
    assert "/bill/" in paid.headers["Location"]
    bill_page = client.get(paid.headers["Location"])
    assert bill_page.status_code == 200
    assert b"TOTAL PAID" in bill_page.data
    assert next(b for b in read_db(app)["bookings"] if b["booking_id"] == booking_id)["payment_status"] == "paid"

    ticket = client.get(f"/ticket/{booking_id}")
    assert ticket.status_code == 200
    assert booking_id.encode() in ticket.data

    cancel = client.post(f"/cancel-ticket/{booking_id}", data={"csrf_token": get_csrf(client, "/my-tickets")})
    assert cancel.status_code == 302
    data = read_db(app)
    cancelled = next(b for b in data["bookings"] if b["booking_id"] == booking_id)
    assert cancelled["verification_status"] == "cancelled"
    assert data["movies"][0]["available_seats"] == seats_before

    client.post(f"/cancel-ticket/{booking_id}", data={"csrf_token": get_csrf(client, "/my-tickets")})
    assert read_db(app)["movies"][0]["available_seats"] == seats_before


def test_booking_rejects_invalid_input(app, client):
    signup(client)
    for quantity in ("0", "11", "abc", "-2"):
        token, form_token = booking_form(client)
        response = client.post(
            "/book/1",
            data={
                "csrf_token": token,
                "form_token": form_token,
                "customer_name": "Alice",
                "contact_number": "+1 555 0100",
                "quantity": quantity,
            },
        )
        assert response.status_code == 400, quantity
    assert read_db(app)["bookings"] == []


def test_booking_prevents_oversell(app, client):
    signup(client)
    data = read_db(app)
    data["movies"][0]["available_seats"] = 1
    write_db(app, data)

    response = create_booking(client, quantity=2)
    assert response.status_code == 400
    assert b"Only 1 seat" in response.data
    data = read_db(app)
    assert data["bookings"] == []
    assert data["movies"][0]["available_seats"] == 1


def test_booking_duplicate_submission_is_blocked(app, client):
    signup(client)
    token, form_token = booking_form(client)
    payload = {
        "csrf_token": token,
        "form_token": form_token,
        "customer_name": "Alice",
        "contact_number": "+1 555 0100",
        "quantity": "1",
    }
    first = client.post("/book/1", data=payload)
    assert first.status_code == 302
    second = client.post("/book/1", data=payload)
    assert second.status_code == 302
    assert second.headers["Location"].endswith("/my-tickets")
    assert len(read_db(app)["bookings"]) == 1


def test_coupon_api(app, client):
    signup(client)
    csrf = get_csrf(client, "/book/1")
    ok = client.post(
        "/api/validate-coupon",
        json={"code": "welcome20", "subtotal": 50},
        headers={"X-CSRF-Token": csrf},
    )
    assert ok.status_code == 200
    payload = ok.get_json()
    assert payload["valid"] is True
    assert payload["discount_amount"] == 10.0
    assert payload["final_total"] == 40.0

    bad = client.post(
        "/api/validate-coupon",
        json={"code": "NOPE", "subtotal": 50},
        headers={"X-CSRF-Token": csrf},
    )
    assert bad.get_json()["valid"] is False

    missing_csrf = client.post("/api/validate-coupon", json={"code": "WELCOME20", "subtotal": 50})
    assert missing_csrf.status_code == 400


def test_booking_ownership_is_enforced(app, client):
    signup(client, "alice", "alice@example.com")
    response = create_booking(client, quantity=1)
    booking_id = response.headers["Location"].rsplit("/", 1)[-1]
    logout(client)

    signup(client, "bob", "bob@example.com")
    assert client.get(f"/ticket/{booking_id}").status_code == 403
    assert client.get(f"/pay/{booking_id}").status_code == 403
    cancel = client.post(
        f"/cancel-ticket/{booking_id}",
        data={"csrf_token": get_csrf(client, "/my-tickets")},
    )
    assert cancel.status_code in (403, 404)


def test_admin_authorization(client):
    assert client.get("/admin/").status_code == 302
    signup(client)
    assert client.get("/admin/").status_code == 403
    logout(client)
    login_admin(client)
    for path in (
        "/admin/", "/admin/movies", "/admin/bookings", "/admin/users",
        "/admin/coupons", "/admin/settings", "/admin/verify-ticket", "/admin/messages",
    ):
        assert client.get(path).status_code == 200, path


def test_all_authenticated_pages_render(app, client):
    signup(client)
    for path in ("/dashboard", "/my-tickets", "/profile", "/book/1"):
        assert client.get(path).status_code == 200, path
    logout(client)
    login_admin(client)
    for path in (
        "/admin/", "/admin/movies", "/admin/movies/add", "/admin/movies/edit/1",
        "/admin/bookings", "/admin/users", "/admin/coupons", "/admin/coupons/add",
        "/admin/settings", "/admin/verify-ticket", "/admin/messages",
    ):
        assert client.get(path).status_code == 200, path


def test_admin_settings_never_echoes_token(app, client):
    login_admin(client)
    from app import db_update_settings
    with app.app_context():
        db_update_settings(cfb_token="super-secret-token", cfb_base_url="https://cfb.example")
    page = client.get("/admin/settings")
    assert b"super-secret-token" not in page.data
    assert b"A token is saved" in page.data


def test_admin_movie_crud_and_guards(app, client):
    login_admin(client)
    csrf = get_csrf(client, "/admin/movies")

    bad = client.post(
        "/admin/movies/add",
        data={
            "csrf_token": csrf, "title": "Bad Movie", "genre": "Drama",
            "rating": "not-a-number", "ticket_price": "10", "available_seats": "5",
            "status": "published",
        },
    )
    assert bad.status_code == 400

    good = client.post(
        "/admin/movies/add",
        data={
            "csrf_token": csrf, "title": "Test Movie", "genre": "Drama",
            "duration": "1h 30m", "description": "A test.", "director": "Someone",
            "cast": "A, B", "rating": "7.5", "release_date": "2024-01-01",
            "ticket_price": "9.5", "available_seats": "20", "status": "published",
        },
    )
    assert good.status_code == 302
    movie = next(m for m in read_db(app)["movies"] if m["title"] == "Test Movie")
    assert movie["ticket_price"] == 9.5

    toggle = client.post(f"/admin/movies/toggle/{movie['id']}", data={"csrf_token": csrf})
    assert toggle.status_code == 302
    assert next(m for m in read_db(app)["movies"] if m["id"] == movie["id"])["status"] == "hidden"

    sold = client.post(
        f"/admin/movies/edit/{movie['id']}",
        data={
            "csrf_token": csrf, "title": "Test Movie", "genre": "Drama",
            "rating": "7.5", "ticket_price": "9.5", "available_seats": "1",
            "status": "published",
        },
    )
    assert sold.status_code == 302

    from app import db_insert
    with app.app_context():
        db_insert("bookings", {
            "booking_id": "CHX-TEST001", "verification_code": "TESTCODE01",
            "user_id": 1, "movie_id": 1, "customer_name": "Test", "contact_number": "+1 555 0100",
            "quantity": 1, "subtotal": 10.0, "discount_amount": 0.0, "coupon_code": "",
            "total_amount": 10.0, "booking_time": "2024-01-01 10:00:00",
            "verification_status": "pending", "payment_status": "paid",
            "payment_session_key": "test-key",
        })
    protected = client.post("/admin/movies/delete/1", data={"csrf_token": csrf})
    assert protected.status_code == 302
    assert any(m["id"] == 1 for m in read_db(app)["movies"])


def test_admin_verify_requires_payment_and_valid_transitions(app, client):
    signup(client)
    response = create_booking(client, quantity=1)
    booking_id = response.headers["Location"].rsplit("/", 1)[-1]
    logout(client)

    login_admin(client)
    csrf = get_csrf(client, "/admin/verify-ticket")

    unpaid = client.post(
        "/admin/verify-ticket",
        data={"csrf_token": csrf, "code": booking_id, "action": "verify"},
    )
    assert unpaid.status_code == 200
    assert b"has not been paid" in unpaid.data
    assert next(b for b in read_db(app)["bookings"] if b["booking_id"] == booking_id)["verification_status"] == "pending"

    from app import db_update
    with app.app_context():
        booking = next(b for b in read_db(app)["bookings"] if b["booking_id"] == booking_id)
        db_update("bookings", booking["id"], payment_status="paid")

    verified = client.post(
        "/admin/verify-ticket",
        data={"csrf_token": csrf, "code": booking_id, "action": "verify"},
    )
    assert verified.status_code == 200
    assert next(b for b in read_db(app)["bookings"] if b["booking_id"] == booking_id)["verification_status"] == "verified"

    used = client.post(
        "/admin/verify-ticket",
        data={"csrf_token": csrf, "code": booking_id, "action": "use"},
    )
    assert used.status_code == 200
    assert next(b for b in read_db(app)["bookings"] if b["booking_id"] == booking_id)["verification_status"] == "used"

    reuse = client.post(
        "/admin/verify-ticket",
        data={"csrf_token": csrf, "code": booking_id, "action": "use"},
    )
    assert b"already used" in reuse.data


def test_admin_user_guards(app, client):
    signup(client, "bob", "bob@example.com")
    response = create_booking(client, quantity=1)
    assert response.status_code == 302
    logout(client)

    login_admin(client)
    csrf = get_csrf(client, "/admin/users")
    bob = next(u for u in read_db(app)["users"] if u["username"] == "bob")

    deleted = client.post(f"/admin/users/delete/{bob['id']}", data={"csrf_token": csrf})
    assert deleted.status_code == 302
    assert any(u["username"] == "bob" for u in read_db(app)["users"])

    blocked = client.post(f"/admin/users/block/{bob['id']}", data={"csrf_token": csrf})
    assert blocked.status_code == 302
    logout(client)
    assert login(client, "bob", "Password123").status_code == 403


def test_expired_holds_release_seats(app, client):
    signup(client)
    seats_before = read_db(app)["movies"][0]["available_seats"]
    response = create_booking(client, quantity=2)
    booking_id = response.headers["Location"].rsplit("/", 1)[-1]

    data = read_db(app)
    booking = next(b for b in data["bookings"] if b["booking_id"] == booking_id)
    booking["booking_time"] = (datetime.now() - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
    write_db(app, data)

    client.get("/my-tickets")
    data = read_db(app)
    released = next(b for b in data["bookings"] if b["booking_id"] == booking_id)
    assert released["verification_status"] == "cancelled"
    assert data["movies"][0]["available_seats"] == seats_before


def test_payment_verification_fails_closed(app, client):
    from app import db_update_settings

    signup(client)
    response = create_booking(client, quantity=1)
    booking_id = response.headers["Location"].rsplit("/", 1)[-1]
    booking = next(b for b in read_db(app)["bookings"] if b["booking_id"] == booking_id)

    with app.app_context():
        db_update_settings(cfb_token="token", cfb_base_url="http://127.0.0.1:9")

    callback = client.get(
        f"/payment/done?status=success&session_key={booking['payment_session_key']}"
    )
    assert callback.status_code == 302
    assert read_db(app)["bookings"][0]["payment_status"] == "pending"


def test_contact_inbox(app, client):
    csrf = get_csrf(client, "/contact")
    response = client.post(
        "/contact",
        data={
            "csrf_token": csrf,
            "name": "Visitor",
            "email": "visitor@example.com",
            "subject": "Booking Issue",
            "message": "I need help with my booking please.",
        },
    )
    assert response.status_code == 302
    messages = read_db(app)["messages"]
    assert len(messages) == 1
    assert messages[0]["status"] == "new"

    logout(client, "/contact")
    login_admin(client)
    page = client.get("/admin/messages")
    assert page.status_code == 200
    assert b"Booking Issue" in page.data


def test_poster_upload_validation(app, client, tmp_path):
    app.config["UPLOAD_FOLDER"] = str(tmp_path / "posters")
    login_admin(client)
    csrf = get_csrf(client, "/admin/movies")

    def add_with(filename, payload):
        return client.post(
            "/admin/movies/add",
            data={
                "csrf_token": csrf,
                "title": f"Upload {filename}",
                "genre": "Drama",
                "rating": "7",
                "ticket_price": "10",
                "available_seats": "10",
                "status": "published",
                "poster_file": (io.BytesIO(payload), filename),
            },
            content_type="multipart/form-data",
        )

    assert add_with("fake.png", b"this is not an image").status_code == 400
    assert add_with("bad.svg", b"<svg></svg>").status_code == 400
    good = add_with("poster.png", b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    assert good.status_code == 302
    assert list((tmp_path / "posters").glob("poster_*.png"))


# --------------------------------------------------------------------------- #
# Session and CSRF reliability (the "400 session expired" regression)
# --------------------------------------------------------------------------- #
def test_secret_key_persists_across_restarts(tmp_path, monkeypatch):
    monkeypatch.delenv("SECRET_KEY", raising=False)
    path = str(tmp_path / "secret")
    first = application.load_secret_key(path)
    second = application.load_secret_key(path)
    assert first == second
    assert len(first) >= 32
    assert (os.stat(path).st_mode & 0o777) == 0o600


def test_app_instances_share_the_persisted_secret_key(tmp_path, monkeypatch):
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setattr(application, "SECRET_KEY_FILE", str(tmp_path / "secret"))
    config = {
        "TESTING": True,
        "DATABASE_PATH": str(tmp_path / "shared.json"),
        "AUTO_INIT_DB": False,
        "SEED_DEMO_DATA": False,
    }
    first = application.create_app(dict(config))
    second = application.create_app(dict(config))
    assert first.secret_key == second.secret_key


def test_csrf_failure_redirects_back_to_login(client):
    client.get("/login")
    response = client.post(
        "/login",
        data={"csrf_token": "stale", "identifier": "admin", "password": "Admin@1234"},
    )
    assert response.status_code == 303
    assert response.headers["Location"].endswith("/login")


def test_csrf_failure_on_api_returns_json(client):
    client.get("/login")
    response = client.post("/api/validate-coupon", json={"code": "X", "quantity": 1})
    assert response.status_code == 400
    assert response.get_json()["error"] == "csrf_failed"


def test_remember_me_sets_an_expiring_cookie(client):
    token = get_csrf(client, "/login")
    response = client.post(
        "/login",
        data={
            "csrf_token": token,
            "identifier": "admin",
            "password": "Admin@1234",
            "remember": "on",
        },
    )
    assert response.status_code == 302
    assert "Expires=" in response.headers.get("Set-Cookie", "")


def test_session_cookie_is_not_secure_over_http(client):
    response = client.get("/login")
    assert "Secure" not in response.headers.get("Set-Cookie", "")


def test_html_pages_are_not_cached(client):
    response = client.get("/login")
    assert "no-store" in response.headers.get("Cache-Control", "")


def _cookie_expiry(response):
    cookie = response.headers.get("Set-Cookie", "")
    match = re.search(r"Expires=([^;]+)", cookie)
    assert match, f"no Expires in cookie: {cookie}"
    return parsedate_to_datetime(match.group(1))


def test_session_survives_browser_close_without_remember(client):
    token = get_csrf(client, "/login")
    response = client.post(
        "/login",
        data={"csrf_token": token, "identifier": "admin", "password": "Admin@1234"},
    )
    assert response.status_code == 302
    assert _cookie_expiry(response) > datetime.now(timezone.utc) + timedelta(days=20)


def test_remember_me_uses_the_long_lifetime(client):
    token = get_csrf(client, "/login")
    response = client.post(
        "/login",
        data={
            "csrf_token": token,
            "identifier": "admin",
            "password": "Admin@1234",
            "remember": "on",
        },
    )
    assert response.status_code == 302
    assert _cookie_expiry(response) > datetime.now(timezone.utc) + timedelta(days=300)


def test_paid_ticket_is_auto_confirmed_and_usable(app, client):
    signup(client)
    response = create_booking(client, quantity=1)
    booking_id = response.headers["Location"].rsplit("/", 1)[-1]

    pay = client.post(
        f"/pay/{booking_id}/cfb",
        data={
            "csrf_token": get_csrf(client, f"/pay/{booking_id}/cfb"),
            "cardholder": "Alice Example",
            "card_number": "4242 4242 4242 4242",
            "expiry": "12/30",
            "cvc": "123",
        },
    )
    assert pay.status_code == 302

    booking = next(b for b in read_db(app)["bookings"] if b["booking_id"] == booking_id)
    assert booking["payment_status"] == "paid"
    assert booking["verification_status"] == "verified"
    assert booking["verified_by"] == "auto"

    ticket = client.get(f"/ticket/{booking_id}")
    assert ticket.status_code == 200
    assert b"Confirmed" in ticket.data

    logout(client)
    login_admin(client)
    csrf = get_csrf(client, "/admin/verify-ticket")
    used = client.post(
        "/admin/verify-ticket",
        data={"csrf_token": csrf, "code": booking["verification_code"], "action": "use"},
    )
    assert used.status_code == 200
    assert next(
        b for b in read_db(app)["bookings"] if b["booking_id"] == booking_id
    )["verification_status"] == "used"


def test_auto_confirm_migrates_existing_paid_tickets(app):
    from app import auto_confirm_paid_bookings, db_insert

    with app.app_context():
        db_insert(
            "bookings",
            {
                "booking_id": "CHX-OLDPAID",
                "verification_code": "OLDPAID001",
                "user_id": 1,
                "movie_id": 1,
                "customer_name": "Old Customer",
                "contact_number": "+1 555 0100",
                "quantity": 1,
                "subtotal": 10.0,
                "discount_amount": 0.0,
                "coupon_code": "",
                "total_amount": 10.0,
                "booking_time": "2024-01-01 10:00:00",
                "verification_status": "pending",
                "payment_status": "paid",
                "payment_session_key": "old-key",
            },
        )
        assert auto_confirm_paid_bookings() == 1
        booking = next(
            b for b in read_db(app)["bookings"] if b["booking_id"] == "CHX-OLDPAID"
        )
        assert booking["verification_status"] == "verified"
        assert booking["verified_by"] == "auto"
        assert auto_confirm_paid_bookings() == 0


def test_csrf_without_cookies_explains_the_problem(app):
    anonymous = app.test_client()
    response = anonymous.post(
        "/login", data={"identifier": "admin", "password": "Admin@1234"}
    )
    assert response.status_code == 400
    assert b"Blocked the Login Cookie" in response.data


def test_healthz_reports_build_and_session_config(client):
    data = client.get("/healthz").get_json()
    assert data["status"] == "ok"
    assert data["version"] == "2.7.0"
    assert data["auto_confirm_tickets"] is True
    assert data["session_lifetime_days"] == 30
    assert data["remember_lifetime_days"] == 365
    assert data["secret_key_source"] in {"env", "file"}
    assert data["session_cookie_name"] == "chaddinox_session"


def test_sandbox_checkout_rejects_invalid_card(app, client):
    signup(client)
    response = create_booking(client, quantity=1)
    booking_id = response.headers["Location"].rsplit("/", 1)[-1]
    bad = client.post(
        f"/pay/{booking_id}/cfb",
        data={
            "csrf_token": get_csrf(client, f"/pay/{booking_id}/cfb"),
            "cardholder": "Alice Example",
            "card_number": "1234 5678 9012 3456",
            "expiry": "12/30",
            "cvc": "12",
        },
    )
    assert bad.status_code == 400
    booking = next(b for b in read_db(app)["bookings"] if b["booking_id"] == booking_id)
    assert booking["payment_status"] == "pending"
    assert booking["verification_status"] == "pending"


def test_admin_settings_gateway_mode_needs_a_token(app, client):
    login_admin(client)
    csrf = get_csrf(client, "/admin/settings")
    response = client.post(
        "/admin/settings",
        data={
            "csrf_token": csrf,
            "cfb_base_url": "https://cfb.com",
            "payment_mode": "gateway",
        },
    )
    assert response.status_code == 400
    assert b"token is required" in response.data.lower()


def test_admin_settings_can_switch_to_sandbox(app, client):
    login_admin(client)
    csrf = get_csrf(client, "/admin/settings")
    response = client.post(
        "/admin/settings",
        data={
            "csrf_token": csrf,
            "cfb_base_url": "https://cfb.com",
            "payment_mode": "sandbox",
            "business_name": "Chaddinox Cinema",
            "business_address": "",
            "business_phone": "",
            "business_email": "",
            "business_tax_id": "",
            "tax_rate": "0",
            "bill_prefix": "INV",
            "bill_footer": "Thank you for choosing Chaddinox.",
        },
    )
    assert response.status_code == 302
    assert read_db(app)["settings"]["cfb_sandbox"] is True


def test_gateway_failure_falls_back_to_sandbox(app, client):
    from app import db_update_settings

    signup(client)
    response = create_booking(client, quantity=1)
    booking_id = response.headers["Location"].rsplit("/", 1)[-1]
    with app.app_context():
        db_update_settings(
            cfb_token="test-token",
            cfb_base_url="http://127.0.0.1:9",
            cfb_sandbox=False,
        )

    csrf = get_csrf(client, f"/pay/{booking_id}")
    start = client.post(f"/pay/{booking_id}/start", data={"csrf_token": csrf})
    assert start.status_code == 302
    assert start.headers["Location"].endswith(f"/pay/{booking_id}/cfb")

    page = client.get(f"/pay/{booking_id}/cfb")
    assert page.status_code == 200
    assert b"CFB Sandbox" in page.data


def test_session_cookie_uses_a_namespaced_name(client):
    token = get_csrf(client, "/login")
    response = client.post(
        "/login",
        data={"csrf_token": token, "identifier": "admin", "password": "Admin@1234"},
    )
    assert response.status_code == 302
    assert "chaddinox_session=" in response.headers.get("Set-Cookie", "")


def test_legacy_session_cookie_is_cleared(client):
    client.set_cookie("session", "legacy-cookie")
    response = client.get("/")
    cookies = response.headers.getlist("Set-Cookie")
    assert any(cookie.startswith("session=;") for cookie in cookies)


def test_login_accepts_same_origin_post_with_a_lost_session(app):
    anonymous = app.test_client()
    response = anonymous.post(
        "/login",
        data={"identifier": "admin", "password": "Admin@1234"},
        headers={"Origin": "http://localhost"},
    )
    assert response.status_code == 302


def test_login_rejects_cross_origin_post_with_a_lost_session(app):
    anonymous = app.test_client()
    response = anonymous.post(
        "/login",
        data={"identifier": "admin", "password": "Admin@1234"},
        headers={"Origin": "https://evil.example"},
    )
    assert response.status_code == 400


def test_admin_dashboard_revenue_chart_always_has_seven_days(client):
    login_admin(client)
    body = client.get("/admin/").get_data(as_text=True)
    match = re.search(r'id="dailyChart" data-values=\'([^\']+)\'', body)
    assert match
    series = json.loads(unescape(match.group(1)))
    assert len(series) == 7
    assert [point["day"] for point in series] == sorted(point["day"] for point in series)
    assert all(point["rev"] >= 0 for point in series)
