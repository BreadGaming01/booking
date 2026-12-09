# Chaddinox — Cinema Ticket Booking

Chaddinox is a complete cinema booking web app: customers browse the catalogue, reserve seats, apply coupons and pay (CFB gateway or demo mode), then show a verifiable ticket at the door. Staff manage movies, bookings, coupons, users and the contact inbox from an admin panel.

Built with Flask and a single JSON data file — no database server to install.

## Features

**Customers**
- Browse, search and filter the movie catalogue, with featured and coming-soon sections
- Book up to 10 seats per order with server-side availability checks and seat holds
- Add food and accessories to a booking, edit quantities in the cart, and see the itemised total at checkout
- Apply percentage or fixed-amount coupons (validated server-side)
- Pay through the live CFB gateway, or through the built-in CFB Sandbox checkout for testing
- Scan-to-pay QR screen for live gateway payments, with automatic status polling
- Automatic invoice/bill after every verified payment, with QR verification, print view and A4/A5/58 mm/80 mm PDF
- Ticket page with booking ID, one scannable QR per ticket, food collection status, print view and PDF download
- Public ticket verification page for door staff; used tickets are rejected on the next scan
- Paid tickets are confirmed automatically, so the verification code is immediately usable at the gate
- Stay signed in across browser restarts (30 days, one year with "remember me") until you log out
- Cancel an unused booking (pending or confirmed) and release its seats and food stock automatically
- Dashboard, booking history, profile and password management
- Contact form that creates a real message for staff

**Administrators**
- Dashboard with revenue, bookings, genre and daily charts
- Movie CRUD with poster upload (type/size validated) or poster URL
- Booking search and status filtering
- Food and accessories catalogue with categories, prices, stock, availability, image upload and revenue/collection reporting
- Ticket verification workflow: scan a confirmed ticket, mark it used once, and collect food items without changing ticket status
- Booking filters for payment, ticket status, food collection state and individual products
- Coupon management with usage limits
- User management (block/unblock, delete only when no bookings exist)
- Contact inbox with handled/new states
- Business, billing and CFB settings in one admin page (name, address, phone, email, tax ID, tax rate, bill prefix/footer)
- CFB gateway configuration (token is write-only and never echoed back), optional webhook signing secret
- All bills list, plus the same bill view/PDF as customers

## Tech stack

- Python 3.10+ / Flask 3.1
- Jinja2 templates, hand-written CSS and vanilla JavaScript (no build step)
- JSON storage with inter-process file locking and atomic writes
- Gunicorn for production serving

## Quick start

### One command (recommended)

```bash
./start.sh
```

On Windows, double-click `start.bat` or run it from a terminal. The launcher:

1. Finds Python 3.10+ (including Alpine Linux),
2. creates `.venv` and installs `requirements.txt`,
3. creates `.env` and generates a random `SECRET_KEY`,
4. creates the data directories and initialises `db.json`,
5. starts the app on `http://127.0.0.1:5000`.

Re-running it keeps your database and `.env`. To stop, press `Ctrl+C`.

### Manual

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # then set SECRET_KEY
python app.py
```

### Docker

```bash
cp .env.example .env               # optional; Compose supplies defaults
docker compose up --build
```

Open <http://127.0.0.1:5000>. The database lives in the `chaddinox-data` volume, so it survives rebuilds. To reset a demo, remove the volume with `docker compose down -v`.

The first run creates `db.json`, seeds the sample catalogue and creates an administrator:

| Username | Password |
| --- | --- |
| `admin` | `Admin@1234` |

Change that password after logging in (or set `ADMIN_PASSWORD` in `.env` before the first run). The administrator is only created when the username does not already exist.

### Run on your LAN (phone, tablet, another laptop)

`python app.py` binds to `0.0.0.0`, so it is already reachable from your local network. On startup it prints both addresses:

```
Chaddinox is running:
  Local:   http://127.0.0.1:5000
  Network: http://192.168.1.23:5000  (open this from phones on the same Wi-Fi)
```

Open the **Network** address on any device connected to the same Wi-Fi. If it does not load:

- Allow inbound TCP port 5000 in your firewall (`sudo ufw allow 5000/tcp` on Ubuntu).
- Make sure both devices are on the same network and the router is not using client isolation.
- Do not use `127.0.0.1` from another device — that always means "this device".

Production/LAN server alternative:

```bash
gunicorn --bind 0.0.0.0:5000 --workers 2 wsgi:app
```

## Configuration

Copy `.env.example` to `.env`. Every value is optional; sensible defaults apply.

| Variable | Default | Purpose |
| --- | --- | --- |
| `SECRET_KEY` | saved to `.secret_key` | Session signing. When unset, a random key is generated once and stored in `.secret_key` (mode 600), so restarts and multiple workers keep sessions. Set it explicitly in production if you prefer. |
| `HOST` / `PORT` | `0.0.0.0` / `5000` | Bind address used by `python app.py`. |
| `FLASK_DEBUG` | `0` | Never enable in production. |
| `PENDING_HOLD_MINUTES` | `30` | Unpaid bookings release their seats after this window. `0` disables expiry. |
| `AUTO_CONFIRM_TICKETS` | `1` | Confirm paid tickets automatically so they can be scanned and used. Set to `0` for manual verification. |
| `CFB_SANDBOX` | `1` if no token | Seed Sandbox mode on first run. Admin → Business & CFB overrides it at runtime. |
| `SESSION_LIFETIME_DAYS` | `30` | Days a normal session stays valid; the expiry slides on every request. |
| `REMEMBER_LIFETIME_DAYS` | `365` | Days a "keep me signed in" session stays valid. |
| `MAX_TICKETS_PER_BOOKING` | `10` | Upper limit per order. |
| `ALLOW_DEMO_PAYMENTS` | `1` | Allows the simulated payment button when no CFB token is configured. Set `0` in production. |
| `CFB_TOKEN` / `CFB_BASE_URL` | empty / `https://cfb.com` | Initial gateway settings for a fresh database (also editable in Admin → Business & CFB). |
| `CFB_WEBHOOK_SECRET` | empty | Optional HMAC secret for `X-CFB-Signature` callbacks. Callbacks are still verified with `/api/pay/verify` when unset. |
| `BUSINESS_NAME` / `BUSINESS_ADDRESS` / `BUSINESS_PHONE` / `BUSINESS_EMAIL` / `BUSINESS_TAX_ID` | `Chaddinox Cinema` / empty | Printed on every bill. Also editable in the admin UI. |
| `TAX_RATE` | `0` | Tax percentage included in ticket prices. `0` hides the tax line. |
| `BILL_PREFIX` / `BILL_FOOTER` | `INV` / thank-you text | Bill number prefix and receipt footer. |
| `DATABASE_PATH` | `db.json` | JSON data file. Docker uses `/data/db.json`. |
| `ADMIN_USERNAME` / `ADMIN_EMAIL` / `ADMIN_PASSWORD` | `admin` / `admin@chaddinox.com` / `Admin@1234` | First-run administrator. |
| `SEED_DEMO_DATA` | `1` | Seeds the sample catalogue when the database has no movies. |
| `TRUST_PROXY_HEADERS` | `0` | Trust `X-Forwarded-For` / `X-Forwarded-Proto` behind a reverse proxy (client IP and HTTPS detection). |

## Payments

Admins choose the payment mode in **Admin → Business & CFB**:

| Mode | What happens |
| --- | --- |
| **CFB Sandbox** | The app opens its own checkout page (`/pay/<booking>/cfb`). Any valid test card works — use `4242 4242 4242 4242`, a future expiry and any 3-digit CVC. The ticket is confirmed immediately and no money is charged. |
| **Live CFB Gateway** | The app calls `GET <base>/api/pay/initiate`, stores the returned payment URL, and shows a QR code plus a copy/open button. The customer can also pay on the provider page. The app verifies with `GET <base>/api/pay/verify` before confirming the ticket. Requires a reachable base URL and a valid token. |

The QR screen polls `/pay/<booking>/status` every few seconds. The callback URL is `GET/POST /payment/done?status=success&session_key=...&txn=...`. Every callback verifies the provider response, the session key and the exact amount before marking the booking paid. A mismatch is rejected and logged; no ticket or bill is issued. A callback can be retried safely: the bill is created exactly once per booking.

The default is Sandbox when no token is configured. When you save Live mode the app probes the base URL and warns you if it returns an error, so an expired tunnel or Replit URL is obvious immediately. If a live payment attempt cannot reach the gateway and `ALLOW_DEMO_PAYMENTS=1`, the app opens the sandbox checkout automatically instead of leaving the booking pending. A successful payment confirms the ticket automatically; staff then scan the code in **Admin → Scan & Validate** and mark it used at the entrance.

## Data storage and admin settings

Admin changes (business details, tax, bill prefix/footer, CFB URL, token, payment mode, movies, coupons, users) are saved in `db.json`. Bills are stored in the same file, one per paid booking. The file is intentionally in `.gitignore` because it contains customer data, and `.env`/`.secret_key` are ignored because they contain secrets. Keep `db.json` on a persistent disk (or set `DATABASE_PATH`) so settings survive a redeploy. To seed payment settings on a fresh clone, copy `.env.example` to `.env` and set `CFB_BASE_URL`, `CFB_TOKEN` and `CFB_SANDBOX`.

## Data storage

`db.json` holds users, movies, bookings, carts, tickets, ticket redemptions, accessories, accessory categories, accessory collections, payments, bills, coupons, messages, audit logs and business/gateway settings. Writes are atomic (temp file + `os.replace`) and guarded by an inter-process lock, so concurrent requests cannot corrupt the file or oversell seats.

- A corrupt file is copied to `db.json.corrupt-<timestamp>` and the request fails loudly instead of silently wiping data.
- `db.json.lock` is a runtime lock file and is ignored by Git.
- To reset a local demo, stop the app, delete `db.json`, and start it again.
- `db.json` is intentionally **not committed**: it holds customer contact data. A fresh clone creates and seeds it on first start.
- Upgrading from the original app? Copy your existing `db.json` next to `app.py` before starting; no migration step is required.

Back up by copying `db.json` while the app is stopped (or after a clean shutdown).

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```

The suite covers public pages, CSRF enforcement, signup/login/logout, safe redirects, the full booking → payment → ticket → cancellation flow, oversell and duplicate-submission protection, coupon validation, ownership checks, admin authorization, movie CRUD guards, verification transitions, expired seat holds, fail-closed payment verification, the contact inbox and upload validation. `tests/test_accessories.py` covers the accessory catalogue, cart totals, stock reservation and release, ticket PDFs, public ticket verification, admin scanning, duplicate-scan rejection and food collection. `tests/test_payments.py` starts a real local CFB-compatible HTTP server and exercises QR generation, status polling, amount-mismatch rejection, callback idempotency, bill creation, PDF output and public bill verification. Tests use an isolated temporary database.

## Production deployment

1. Set `SECRET_KEY` to a long random value.
2. Set `SESSION_COOKIE_SECURE=1` and serve over HTTPS (nginx/Caddy in front of Gunicorn).
3. Set `ALLOW_DEMO_PAYMENTS=0` once a real CFB token is configured.
4. Run behind a process manager:

```bash
gunicorn --bind 0.0.0.0:5000 --workers 2 --access-logfile - wsgi:app
```

5. Persist `db.json` and `static/uploads/posters/` on a volume if you use containers.

Docker:

```bash
docker compose up --build -d
docker compose logs -f
```

The image is Debian slim based, so the pinned dependencies install from prebuilt wheels. The container runs as a non-root user, stores data in `/data`, and has a `/healthz` healthcheck.

## Project structure

```
app.py                 Application factory, routes, storage, billing, QR and PDF helpers
wsgi.py                WSGI entry point
start.sh / start.bat   One-command launchers (POSIX / Windows)
Dockerfile             Slim Python image with gunicorn and healthcheck
docker-compose.yml     One-service Compose stack with a persistent data volume
db.json                Runtime data file (created on first start; not committed)
templates/             Jinja templates (public, auth, admin, errors)
static/css/style.css   Design system and responsive layout
static/js/script.js    Progressive enhancement (nav, carousel, charts, busy forms)
static/uploads/        Uploaded movie posters
tests/                 Pytest suite
.secret_key            Auto-generated session key (created on first start; not committed)
```

## Security notes

- CSRF tokens are required on every state-changing request, including JSON endpoints.
- Passwords are hashed with Werkzeug (scrypt) and sessions rotate on login.
- Authorization is enforced server-side: customers can only see and cancel their own bookings; admin routes require an admin account and reject blocked users.
- Content-Security-Policy with per-request nonces, `X-Frame-Options: DENY`, `nosniff` and a restrictive referrer policy are sent on every response.
- Login, signup, booking, coupon and contact endpoints are rate limited per client IP.
- Sessions are persistent (30 days, 365 with "remember me") and refreshed on each request; logging out clears the cookie.
- Uploads are restricted to PNG/JPG/WEBP/GIF, checked by magic bytes and capped at 5 MB.
- Payment callbacks are verified server-side and **fail closed** if the gateway cannot be reached.
- Money and seat counts are recalculated on the server; client-side totals are display-only.

## Troubleshooting

### Confirm you are running the current build

Open `/healthz`. A current build returns `"version": "2.7.0"` together with the session and ticket settings. The footer also shows `v2.7.0`. If `/healthz` is missing or the version is older, an old process is still running: stop it and start the app again.

### "400 session expired" on login or admin forms

That message means the browser sent a form whose CSRF token does not match the session cookie that rendered it. The app now handles the usual causes automatically:

- The session cookie is named `chaddinox_session`, so another Flask app on the same host or port cannot overwrite it.
- A stable key is stored in `.secret_key` when `SECRET_KEY` is unset, so restarts and multiple gunicorn workers share sessions.
- Session cookies are marked `Secure` only when the request is HTTPS, so plain `http://<lan-ip>:5000` works even if an old `.env` still contains `SESSION_COOKIE_SECURE=1`.
- HTML responses use `Cache-Control: no-store`, preventing a stale form from being submitted after logout.
- When a token really is stale, the app redirects back with a fresh form and a warning instead of a dead-end error page.
- A same-origin login POST is accepted even if the old session cookie was lost, so a stale login page cannot lock you out. Cross-site posts are still rejected.
- Old `session` cookies from earlier versions are deleted automatically.

If it still happens:

1. Clear cookies for the site once (or use a private window) and reload `/login`.
2. Keep `SECRET_KEY` stable between starts and make sure every worker loads the same `.env`.
3. Changing `SECRET_KEY` invalidates all existing sessions by design.
4. Check the log line `CSRF check failed ...`:
   - `session token missing` — the browser is not sending cookies (blocked cookies, embedded third-party iframe, or a proxy stripping `Set-Cookie`).
   - `submitted token missing` — the page was cached or old; reload it.
5. Open the app in a normal browser tab rather than an embedded preview iframe, which can block third-party cookies.

### The CFB payment page does not open

Check **Admin → Business & CFB**. If the mode is Live, the saved base URL must be reachable; an expired Replit/tunnel URL returns 404 and the app shows a warning when you save it. With `ALLOW_DEMO_PAYMENTS=1` an unreachable gateway falls back to the sandbox checkout automatically, so the booking can still be paid and confirmed. Switch to **CFB Sandbox** to always use the built-in checkout, or paste a live gateway URL and token.

### "Your Browser Blocked the Login Cookie"

This page means the POST arrived with no cookie at all, so the server had no session to match the form against. Allow cookies for the site, leave private/incognito mode, open the app in a normal tab, and make sure any tunnel or port forwarder passes `Set-Cookie` and `Cookie` headers. Clear old cookies for the address once, then reload `/login`.

## Known limitations

- JSON storage is designed for a single host. For multiple app servers, move to PostgreSQL or similar.
- Rate limiting is in-memory per worker; use Redis for a multi-worker, multi-host deployment.
- Email/SMS notifications are not sent; tickets are shown in-app and can be printed.
- The cinema model sells tickets per movie, not per showtime — this matches the original application.
- Food stock is reserved when it is added to a cart and released when the cart expires or is cancelled. Collected food is never returned to stock.
- Tickets are auto-confirmed after payment by default. Set `AUTO_CONFIRM_TICKETS=0` if staff must check every payment before a ticket becomes valid.
- Real payments require a configured CFB gateway; Sandbox mode is test-only and never charges money.

## License

Provided as-is for the Chaddinox booking project.
