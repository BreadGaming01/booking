import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from conftest import create_booking, get_csrf, read_db, signup


@pytest.fixture()
def cfb_server():
    state = {
        "status": "pending",
        "amount": 0.0,
        "session_key": "",
        "txn": "CFB-TXN-1",
        "ref": 42,
        "paid_at": "2026-03-21 13:00:00",
        "port": 0,
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _json(self, payload):
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            if parsed.path == "/api/pay/initiate":
                state["session_key"] = params.get("session_key", [""])[0]
                state["amount"] = float(params.get("requiredamount", ["0"])[0])
                self._json(
                    {
                        "payment_url": (
                            f"http://127.0.0.1:{state['port']}"
                            f"/checkout/{state['session_key']}"
                        )
                    }
                )
                return
            if parsed.path == "/api/pay/verify":
                key = params.get("session_key", [""])[0]
                if key != state["session_key"]:
                    self._json({"status": "unknown"})
                    return
                self._json(
                    {
                        "status": state["status"],
                        "amount": state["amount"],
                        "session_key": key,
                        "txn": state["txn"],
                        "ref": state["ref"],
                        "paid_at": state["paid_at"],
                    }
                )
                return
            if parsed.path.startswith("/checkout/"):
                body = b"<html><body>test checkout</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state["port"] = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield SimpleNamespace(base_url=f"http://127.0.0.1:{state['port']}", state=state)
    server.shutdown()
    server.server_close()


def _configure_cfb(app, base_url):
    from app import db_update_settings

    with app.app_context():
        db_update_settings(
            cfb_base_url=base_url,
            cfb_token="test-token",
            cfb_sandbox=False,
            business_name="Test Cinema",
            business_address="1 Test Street",
            business_phone="+1 555 0111",
            business_email="billing@test.example",
            tax_rate=0,
            bill_prefix="TST",
        )


def _booking(app, client):
    signup(client)
    response = create_booking(client, quantity=2)
    assert response.status_code == 302
    booking_id = response.headers["Location"].rsplit("/", 1)[-1]
    booking = next(
        b for b in read_db(app)["bookings"] if b["booking_id"] == booking_id
    )
    return booking_id, booking


def test_qr_payment_bill_pdf_and_idempotency(app, client, cfb_server):
    booking_id, booking = _booking(app, client)
    _configure_cfb(app, cfb_server.base_url)

    csrf = get_csrf(client, f"/pay/{booking_id}")
    start = client.post(f"/pay/{booking_id}/start", data={"csrf_token": csrf})
    assert start.status_code == 302
    assert start.headers["Location"].endswith(f"/pay/{booking_id}/qr")

    qr_page = client.get(start.headers["Location"])
    assert qr_page.status_code == 200
    assert f"/pay/{booking_id}/qr.svg".encode() in qr_page.data

    qr = client.get(f"/pay/{booking_id}/qr.svg")
    assert qr.status_code == 200
    assert qr.mimetype == "image/svg+xml"
    assert b"<svg" in qr.data

    pending = client.get(f"/pay/{booking_id}/status").get_json()
    assert pending["status"] == "pending"

    cfb_server.state["status"] = "paid"
    paid = client.get(f"/pay/{booking_id}/status").get_json()
    assert paid["status"] == "paid"
    assert "/bill/" in paid["redirect"]

    bill_page = client.get(paid["redirect"])
    assert bill_page.status_code == 200
    assert b"TOTAL PAID" in bill_page.data
    assert b"font-weight: 800" in bill_page.data
    assert b"background: #fff !important" in bill_page.data

    data = read_db(app)
    bills = [b for b in data["bills"] if b["booking_id"] == booking["id"]]
    assert len(bills) == 1
    bill = bills[0]
    assert bill["total_amount"] == booking["total_amount"]
    assert bill["bill_number"].startswith("TST-")
    assert bill["txn"] == "CFB-TXN-1"

    pdf = client.get(f"/bill/{bill['bill_number']}.pdf")
    assert pdf.status_code == 200
    assert pdf.data.startswith(b"%PDF")
    assert b"/Subtype /Image" in pdf.data

    verify = client.get(f"/bill/verify/{bill['bill_token']}")
    assert verify.status_code == 200
    assert b"PAID" in verify.data

    client.get(f"/pay/{booking_id}/status")
    assert len([b for b in read_db(app)["bills"] if b["booking_id"] == booking["id"]]) == 1


def test_callback_rejects_wrong_amount_and_is_idempotent(app, client, cfb_server):
    booking_id, booking = _booking(app, client)
    _configure_cfb(app, cfb_server.base_url)
    key = booking["payment_session_key"]
    total = float(booking["total_amount"])

    cfb_server.state.update(
        status="paid", session_key=key, amount=total + 5, txn="CFB-BAD"
    )
    anonymous = app.test_client()
    bad = anonymous.get(
        f"/payment/done?status=success&session_key={key}&txn=CFB-BAD&amount={total + 5}"
    )
    assert bad.status_code == 302
    assert "/pay/" in bad.headers["Location"]
    assert read_db(app)["bills"] == []

    cfb_server.state.update(amount=total, txn="CFB-GOOD")
    ok = anonymous.get(
        f"/payment/done?status=success&session_key={key}&txn=CFB-GOOD&amount={total}"
    )
    assert ok.status_code == 200
    assert b"Payment verified" in ok.data

    again = anonymous.get(
        f"/payment/done?status=success&session_key={key}&txn=CFB-GOOD&amount={total}"
    )
    assert again.status_code == 200
    bills = [b for b in read_db(app)["bills"] if b["booking_id"] == booking["id"]]
    assert len(bills) == 1
    assert bills[0]["txn"] == "CFB-GOOD"


def test_callback_with_unpaid_status_creates_no_bill(app, client, cfb_server):
    booking_id, booking = _booking(app, client)
    _configure_cfb(app, cfb_server.base_url)
    key = booking["payment_session_key"]
    cfb_server.state.update(status="pending", session_key=key, amount=booking["total_amount"])

    anonymous = app.test_client()
    response = anonymous.get(f"/payment/done?status=success&session_key={key}")
    assert response.status_code == 302
    assert read_db(app)["bills"] == []
