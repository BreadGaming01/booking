import re

from conftest import (
    FORM_TOKEN_RE,
    create_booking,
    get_csrf,
    login,
    login_admin,
    logout,
    read_db,
    signup,
)

CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


def _accessory_ids(app):
    data = read_db(app)
    return data["accessories"][0]["id"], data["accessories"][1]["id"]


def _booking_tokens(client, movie_id=1):
    response = client.get(f"/book/{movie_id}")
    body = response.get_data(as_text=True)
    return CSRF_RE.search(body).group(1), FORM_TOKEN_RE.search(body).group(1)


def _create_with_accessories(app, client, quantity=2, extras=None):
    first, second = _accessory_ids(app)
    extras = extras or {first: 2, second: 1}
    csrf, form_token = _booking_tokens(client)
    payload = {
        "csrf_token": csrf,
        "form_token": form_token,
        "customer_name": "Alice Example",
        "contact_number": "+1 555 0100",
        "quantity": str(quantity),
    }
    payload.update({f"accessory_{key}": str(value) for key, value in extras.items()})
    return client.post("/book/1", data=payload)


def _pay(client, booking_id):
    return client.post(
        f"/pay/{booking_id}/cfb",
        data={
            "csrf_token": get_csrf(client, f"/pay/{booking_id}/cfb"),
            "cardholder": "Alice Example",
            "card_number": "4242 4242 4242 4242",
            "expiry": "12/30",
            "cvc": "123",
        },
    )


def test_seeded_catalogue_and_booking_page(app, client):
    data = read_db(app)
    assert data["accessory_categories"]
    assert data["accessories"]
    signup(client)
    response = client.get("/book/1")
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Choose your food" in body
    for product in data["accessories"][:3]:
        assert product["name"] in body


def test_booking_with_accessories_creates_tickets_payment_and_bill(app, client):
    data = read_db(app)
    first, second = _accessory_ids(app)
    stock_before = {a["id"]: a["stock_quantity"] for a in data["accessories"]}
    signup(client)
    response = _create_with_accessories(app, client, quantity=2, extras={first: 2, second: 1})
    assert response.status_code == 302
    booking_id = response.headers["Location"].rsplit("/", 1)[-1]

    booking = next(b for b in read_db(app)["bookings"] if b["booking_id"] == booking_id)
    assert len(booking["accessories"]) == 2
    assert booking["accessory_subtotal"] > 0
    expected = round(booking["subtotal"] + booking["accessory_subtotal"] - booking["discount_amount"], 2)
    assert booking["total_amount"] == expected
    after = {a["id"]: a["stock_quantity"] for a in read_db(app)["accessories"]}
    assert after[first] == stock_before[first] - 2
    assert after[second] == stock_before[second] - 1

    assert _pay(client, booking_id).status_code == 302
    fresh = read_db(app)
    booking = next(b for b in fresh["bookings"] if b["booking_id"] == booking_id)
    assert booking["payment_status"] == "paid"
    tickets = [t for t in fresh["tickets"] if t["booking_id"] == booking["id"]]
    assert len(tickets) == 2
    assert all(t["status"] == "valid" for t in tickets)
    assert any(p["booking_id"] == booking["id"] for p in fresh["payments"])
    bill = next(b for b in fresh["bills"] if b["booking_id"] == booking["id"])
    assert bill["accessory_subtotal"] == booking["accessory_subtotal"]
    assert len(bill["items"]) == 3

    pdf = client.get(f"/ticket/{booking_id}/{tickets[0]['ticket_id']}.pdf")
    assert pdf.status_code == 200
    assert pdf.mimetype == "application/pdf"
    assert pdf.data.startswith(b"%PDF")
    assert "attachment" in pdf.headers["Content-Disposition"]


def test_overstock_rejected_and_stock_unchanged(app, client):
    data = read_db(app)
    first = data["accessories"][0]["id"]
    from app import db_update

    with app.app_context():
        db_update("accessories", first, stock_quantity=1)
    signup(client)
    response = _create_with_accessories(app, client, quantity=1, extras={first: 2})
    assert response.status_code == 400
    assert not read_db(app)["bookings"]
    assert next(a for a in read_db(app)["accessories"] if a["id"] == first)["stock_quantity"] == 1


def test_cart_update_recalculates_total_and_stock(app, client):
    data = read_db(app)
    first, second = _accessory_ids(app)
    signup(client)
    response = _create_with_accessories(app, client, quantity=1, extras={first: 1})
    booking_id = response.headers["Location"].rsplit("/", 1)[-1]
    stock_after_booking = next(a for a in read_db(app)["accessories"] if a["id"] == first)["stock_quantity"]

    page = client.get("/cart")
    assert page.status_code == 200
    token = CSRF_RE.search(page.get_data(as_text=True)).group(1)
    update = client.post(
        f"/cart/{booking_id}/accessories",
        data={"csrf_token": token, f"accessory_{first}": "0", f"accessory_{second}": "3"},
    )
    assert update.status_code == 302
    booking = next(b for b in read_db(app)["bookings"] if b["booking_id"] == booking_id)
    assert [line["accessory_id"] for line in booking["accessories"]] == [second]
    assert booking["accessories"][0]["quantity"] == 3
    fresh = read_db(app)
    assert next(a for a in fresh["accessories"] if a["id"] == first)["stock_quantity"] == stock_after_booking + 1
    assert next(a for a in fresh["accessories"] if a["id"] == second)["stock_quantity"] == 97


def test_cancel_cart_restores_stock_and_seats(app, client):
    first = read_db(app)["accessories"][0]["id"]
    stock_before = next(a for a in read_db(app)["accessories"] if a["id"] == first)["stock_quantity"]
    signup(client)
    response = _create_with_accessories(app, client, quantity=1, extras={first: 2})
    booking_id = response.headers["Location"].rsplit("/", 1)[-1]
    before = read_db(app)
    movie_seats = next(m for m in before["movies"] if m["id"] == 1)["available_seats"]
    token = get_csrf(client, "/cart")
    cancel = client.post(f"/cart/{booking_id}/cancel", data={"csrf_token": token})
    assert cancel.status_code == 302
    after = read_db(app)
    booking = next(b for b in after["bookings"] if b["booking_id"] == booking_id)
    assert booking["verification_status"] == "cancelled"
    assert next(a for a in after["accessories"] if a["id"] == first)["stock_quantity"] == stock_before
    assert next(m for m in after["movies"] if m["id"] == 1)["available_seats"] == movie_seats + 1


def test_ticket_pdf_is_private_to_owner(app, client):
    signup(client)
    response = create_booking(client, quantity=1)
    booking_id = response.headers["Location"].rsplit("/", 1)[-1]
    _pay(client, booking_id)
    booking = next(b for b in read_db(app)["bookings"] if b["booking_id"] == booking_id)
    ticket = next(t for t in read_db(app)["tickets"] if t["booking_id"] == booking["id"])

    logout(client)
    signup(client, username="bob", email="bob@example.com")
    assert client.get(f"/ticket/{booking_id}/{ticket['ticket_id']}.pdf").status_code == 403
    public = client.get(f"/ticket/verify/{ticket['ticket_token']}")
    assert public.status_code == 200
    assert ticket["ticket_id"].encode() in public.data


def test_admin_scan_marks_used_once_and_collects_food(app, client):
    first = read_db(app)["accessories"][0]["id"]
    signup(client)
    response = _create_with_accessories(app, client, quantity=1, extras={first: 2})
    booking_id = response.headers["Location"].rsplit("/", 1)[-1]
    _pay(client, booking_id)
    fresh = read_db(app)
    booking = next(b for b in fresh["bookings"] if b["booking_id"] == booking_id)
    ticket = next(t for t in fresh["tickets"] if t["booking_id"] == booking["id"])

    logout(client)
    login_admin(client)
    token = get_csrf(client, "/admin/scan")
    used = client.post(
        "/admin/scan",
        data={"csrf_token": token, "code": ticket["ticket_token"], "action": "mark_used"},
    )
    assert used.status_code == 200
    assert b"marked as USED" in used.data
    assert next(t for t in read_db(app)["tickets"] if t["id"] == ticket["id"])["status"] == "used"

    token = get_csrf(client, "/admin/scan")
    duplicate = client.post(
        "/admin/scan",
        data={"csrf_token": token, "code": ticket["ticket_token"], "action": "mark_used"},
    )
    assert b"TICKET ALREADY USED" in duplicate.data
    assert len(read_db(app)["redemptions"]) == 1

    token = get_csrf(client, "/admin/scan")
    collect = client.post(
        "/admin/scan",
        data={
            "csrf_token": token,
            "code": ticket["ticket_token"],
            "action": "collect",
            "accessory_id": str(first),
            "quantity": "1",
        },
    )
    assert collect.status_code == 200
    line = next(
        line for line in next(b for b in read_db(app)["bookings"] if b["id"] == booking["id"])["accessories"]
        if line["accessory_id"] == first
    )
    assert line["collected_quantity"] == 1
    assert len(read_db(app)["accessory_collections"]) == 1


def test_admin_cash_booking_issues_tickets_to_customer(app, client):
    signup(client)
    logout(client)
    login_admin(client)
    data = read_db(app)
    customer = next(u for u in data["users"] if u["username"] == "alice")
    product = data["accessories"][0]["id"]
    token = get_csrf(client, "/admin/bookings/create")
    response = client.post(
        "/admin/bookings/create",
        data={
            "csrf_token": token,
            "user_id": str(customer["id"]),
            "movie_id": "1",
            "quantity": "1",
            "customer_name": "Alice Example",
            "contact_number": "+1 555 0100",
            "cash_collected": "1",
            f"accessory_{product}": "2",
        },
    )
    assert response.status_code == 302
    fresh = read_db(app)
    booking = fresh["bookings"][-1]
    assert booking["payment_method"] == "CASH"
    assert booking["payment_status"] == "paid"
    assert booking["cash_collected"] is True
    assert booking["user_id"] == customer["id"]
    assert len([t for t in fresh["tickets"] if t["booking_id"] == booking["id"]]) == 1
    assert any(p["booking_id"] == booking["id"] and p["method"] == "CASH" for p in fresh["payments"])


def test_admin_accessory_crud(app, client):
    login_admin(client)
    assert client.get("/admin/accessories").status_code == 200
    assert client.get("/admin/accessories/categories").status_code == 200
    category = read_db(app)["accessory_categories"][0]["id"]
    token = get_csrf(client, "/admin/accessories/add")
    created = client.post(
        "/admin/accessories/add",
        data={
            "csrf_token": token,
            "name": "Test Pretzel",
            "description": "Warm salted pretzel",
            "category_id": str(category),
            "price": "3.50",
            "stock_quantity": "12",
            "display_order": "99",
            "status": "available",
            "is_active": "1",
        },
    )
    assert created.status_code == 302
    product = next(a for a in read_db(app)["accessories"] if a["name"] == "Test Pretzel")
    token = get_csrf(client, f"/admin/accessories/edit/{product['id']}")
    edited = client.post(
        f"/admin/accessories/edit/{product['id']}",
        data={
            "csrf_token": token,
            "name": "Test Pretzel",
            "category_id": str(category),
            "price": "4.00",
            "stock_quantity": "10",
            "display_order": "99",
            "status": "available",
            "is_active": "1",
        },
    )
    assert edited.status_code == 302
    assert next(a for a in read_db(app)["accessories"] if a["id"] == product["id"])["price"] == 4.0
    token = get_csrf(client, "/admin/accessories")
    deleted = client.post(
        f"/admin/accessories/delete/{product['id']}", data={"csrf_token": token}
    )
    assert deleted.status_code == 302
    assert not any(a["id"] == product["id"] for a in read_db(app)["accessories"])


def test_admin_order_filters_and_detail_render(app, client):
    signup(client)
    response = _create_with_accessories(app, client, quantity=1)
    booking_id = response.headers["Location"].rsplit("/", 1)[-1]
    _pay(client, booking_id)
    logout(client)
    login_admin(client)
    assert client.get("/admin/bookings").status_code == 200
    filtered = client.get("/admin/bookings?collection=not_collected")
    assert filtered.status_code == 200
    detail = client.get(f"/admin/bookings/{booking_id}")
    assert detail.status_code == 200
    assert booking_id.encode() in detail.data


def test_cart_update_validation_does_not_release_stock(app, client):
    first = read_db(app)["accessories"][0]["id"]
    signup(client)
    response = _create_with_accessories(app, client, quantity=1, extras={first: 1})
    booking_id = response.headers["Location"].rsplit("/", 1)[-1]
    stock_after_booking = next(a for a in read_db(app)["accessories"] if a["id"] == first)["stock_quantity"]

    token = get_csrf(client, "/cart")
    update = client.post(
        f"/cart/{booking_id}/accessories",
        data={"csrf_token": token, f"accessory_{first}": "999"},
    )
    assert update.status_code == 302
    assert next(a for a in read_db(app)["accessories"] if a["id"] == first)["stock_quantity"] == stock_after_booking
    booking = next(b for b in read_db(app)["bookings"] if b["booking_id"] == booking_id)
    assert len(booking["accessories"]) == 1
    assert booking["accessories"][0]["quantity"] == 1


def test_collected_food_blocks_online_cancellation(app, client):
    first = read_db(app)["accessories"][0]["id"]
    signup(client)
    response = _create_with_accessories(app, client, quantity=1, extras={first: 2})
    booking_id = response.headers["Location"].rsplit("/", 1)[-1]
    _pay(client, booking_id)
    booking = next(b for b in read_db(app)["bookings"] if b["booking_id"] == booking_id)
    ticket = next(t for t in read_db(app)["tickets"] if t["booking_id"] == booking["id"])
    stock_after_payment = next(a for a in read_db(app)["accessories"] if a["id"] == first)["stock_quantity"]

    logout(client)
    login_admin(client)
    token = get_csrf(client, "/admin/scan")
    collected = client.post(
        "/admin/scan",
        data={
            "csrf_token": token,
            "code": ticket["ticket_token"],
            "action": "collect",
            "accessory_id": str(first),
            "quantity": "1",
        },
    )
    assert collected.status_code == 200
    logout(client)
    login(client)

    token = get_csrf(client, "/my-tickets")
    cancelled = client.post(f"/cancel-ticket/{booking_id}", data={"csrf_token": token})
    assert cancelled.status_code == 302
    fresh = read_db(app)
    assert next(b for b in fresh["bookings"] if b["booking_id"] == booking_id)["verification_status"] == "verified"
    assert next(a for a in fresh["accessories"] if a["id"] == first)["stock_quantity"] == stock_after_payment
