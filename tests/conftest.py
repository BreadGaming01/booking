import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as application  # noqa: E402

CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')
FORM_TOKEN_RE = re.compile(r'name="form_token" value="([^"]+)"')


@pytest.fixture()
def app(tmp_path):
    application.rate_limiter.reset()
    db_path = str(tmp_path / "test-db.json")
    application.app = application.create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test-secret",
            "DATABASE_PATH": db_path,
            "AUTO_INIT_DB": True,
            "SEED_DEMO_DATA": True,
            "ADMIN_USERNAME": "admin",
            "ADMIN_EMAIL": "admin@example.com",
            "ADMIN_PASSWORD": "Admin@1234",
            "ALLOW_DEMO_PAYMENTS": True,
            "PENDING_HOLD_MINUTES": 30,
            "CSRF_ENABLED": True,
        }
    )
    yield application.app
    application.rate_limiter.reset()


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def store(app):
    return app.extensions["chaddinox_store"]


def get_csrf(client, path="/login"):
    response = client.get(path)
    match = CSRF_RE.search(response.get_data(as_text=True))
    assert match, f"no CSRF token found on {path}"
    return match.group(1)


def signup(client, username="alice", email="alice@example.com", password="Password123"):
    token = get_csrf(client, "/signup")
    return client.post(
        "/signup",
        data={
            "csrf_token": token,
            "full_name": "Alice Example",
            "username": username,
            "email": email,
            "phone": "+1 555 0100",
            "password": password,
            "confirm_password": password,
        },
    )


def login(client, identifier="alice", password="Password123"):
    token = get_csrf(client, "/login")
    return client.post(
        "/login",
        data={"csrf_token": token, "identifier": identifier, "password": password},
    )


def logout(client, path="/"):
    return client.post("/logout", data={"csrf_token": get_csrf(client, path)})


def login_admin(client):
    return login(client, "admin", "Admin@1234")


def booking_form(client, movie_id=1):
    response = client.get(f"/book/{movie_id}")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    return CSRF_RE.search(body).group(1), FORM_TOKEN_RE.search(body).group(1)


def create_booking(client, movie_id=1, quantity=2, coupon=""):
    token, form_token = booking_form(client, movie_id)
    return client.post(
        f"/book/{movie_id}",
        data={
            "csrf_token": token,
            "form_token": form_token,
            "customer_name": "Alice Example",
            "contact_number": "+1 555 0100",
            "quantity": str(quantity),
            "coupon_code": coupon,
        },
    )


def read_db(app):
    store = app.extensions["chaddinox_store"]
    with store._locked(exclusive=False):
        return store._read_unlocked()


def write_db(app, data):
    app.extensions["chaddinox_store"].write(data)
